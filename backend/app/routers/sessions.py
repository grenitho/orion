"""Session configuration and chat-reset endpoints (/config, /clear-chat)."""

from __future__ import annotations

import json
import os
import re
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter()


class ClearChatRequest(BaseModel):
    project_path: str | None = None
    session_id: str | None = None


def _m():
    from app import main as _main
    return _main


CONFIG_RANGES = {
    "max_iterations": (1, 200),
    "token_budget_threshold": (1000, 200000),
    "subagent_max_per_turn": (1, 10),
    "subagent_max_iterations": (1, 30),
    "subagent_workers_max": (1, 6),
    "inbox_max_files": (1, 20),
}
CONFIG_BOOLEANS = (
    "subagents_enabled",
    "inbox_enabled",
    "mcp_enabled",
    "semantic_auto_index",
)
CONFIG_OTHER = (
    "subagent_models",
    "description",
)


def _config_defaults() -> dict:
    """The same defaults load_orion_config() writes on first touch."""
    return {
        "max_iterations": 20,
        "token_budget_threshold": 12000,
        "subagents_enabled": True,
        "strict_worker_coding": True,
        "subagent_max_per_turn": 3,
        "subagent_max_iterations": 6,
        "subagent_workers_max": 3,
        "mcp_enabled": True,
        "inbox_enabled": True,
        "inbox_max_files": 5,
        "subagent_models": {},
        "description": (
            "Orion settings. Change max_iterations to limit the AI thinking "
            "loop. token_budget_threshold controls when emergency context "
            "pruning occurs. subagents_* control the internal sub-agents "
            "(UPDATE-016). inbox_* control the .orion/inbox drop-zone; "
            "subagent_models pins per-role models (UPDATE-018)."
        ),
        "semantic_auto_index": True,
    }


def _env_summary() -> dict:
    """Key-COUNT-only view of .env for the Model tab."""
    gemini_count = 0
    for name, value in os.environ.items():
        if name.startswith("GEMINI_API_KEY_") and value and value.strip():
            gemini_count += 1

    providers = []
    pattern = re.compile(
        r"^PROVIDER_([1-9][0-9]?)_(NAME|API_KEY|BASE_URL|MODELS|TEMPERATURE)$"
    )
    slots: dict = {}
    for name, value in os.environ.items():
        m = pattern.match(name)
        if not m:
            continue
        idx = int(m.group(1))
        field_name = m.group(2).lower()
        val = (value or "").strip()
        slots.setdefault(idx, {})[field_name] = val
    for idx in sorted(slots):
        slot = slots[idx]
        if not slot.get("api_key"):
            continue
        models = [m.strip() for m in slot.get("models", "").split(",") if m.strip()]
        providers.append(
            {
                "n": idx,
                "name": slot.get("name") or f"Provider {idx}",
                "base_url": slot.get("base_url", ""),
                "models": models,
            }
        )

    fallback_has = bool(os.environ.get("FALLBACK_API_KEY", "").strip())
    fallback_models = [
        m.strip() for m in os.environ.get("FALLBACK_MODELS", "").split(",") if m.strip()
    ]
    cf_has = bool(
        os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        and os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    )
    cf_models = [
        m.strip()
        for m in os.environ.get("CLOUDFLARE_MODELS", "").split(",")
        if m.strip()
    ]

    return {
        "gemini_keys_count": gemini_count,
        "default_model": os.environ.get("DEFAULT_MODEL", "").strip(),
        "gemini_disabled": os.environ.get("GEMINI_DISABLED", "").strip().lower()
        in ("1", "true", "yes", "on"),
        "router_fallback": os.environ.get("ROUTER_FALLBACK", "").strip().lower()
        or "none",
        "providers": providers,
        "fallback": {"has_key": fallback_has, "models": fallback_models},
        "cloudflare": {"has_credentials": cf_has, "models": cf_models},
    }


def validate_orion_config_payload(payload) -> str | None:
    """Return an error string when the incoming orion_config is malformed."""
    m = _m()
    if not isinstance(payload, dict):
        return "orion_config must be an object."

    for key, (lo, hi) in CONFIG_RANGES.items():
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, int):
            return f"'{key}' must be an integer."
        if not (lo <= value <= hi):
            return f"'{key}' must be between {lo} and {hi} (got {value})."

    for key in CONFIG_BOOLEANS:
        if key not in payload:
            continue
        if not isinstance(payload[key], bool):
            return f"'{key}' must be true or false."

    if "subagent_models" in payload:
        err = m.validate_subagent_models(payload["subagent_models"])
        if err:
            return err

    if "description" in payload and not isinstance(payload["description"], str):
        return "'description' must be a string."

    allowed = set(CONFIG_RANGES) | set(CONFIG_BOOLEANS) | set(CONFIG_OTHER)
    unknown = sorted(set(payload) - allowed)
    if unknown:
        return f"unknown key(s) {unknown}; allowed: {sorted(allowed)}."
    return None


@router.get("/config")
async def get_config(project_path: str | None = None):
    """Current orion_config + defaults + ranges + safe env summary."""
    m = _m()
    proj_ctx = m._resolve_project_context(project_path)
    resolved_path = proj_ctx.project_path if proj_ctx else m.context_manager.project_path
    cfg_path = (
        os.path.join(resolved_path, ".orion", "orion_config.json")
        if resolved_path
        else None
    )
    data: dict = {}
    if cfg_path and os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError) as e:
            print(f"[ORION CONFIG WARNING] GET /config could not read file: {e}")

    return {
        "project_path": resolved_path,
        "config_path": cfg_path,
        "orion_config": data,
        "defaults": _config_defaults(),
        "ranges": {k: list(v) for k, v in CONFIG_RANGES.items()},
        "env_summary": _env_summary(),
    }


@router.post("/config")
async def post_config(request: dict):
    """Validate -> atomic write -> live sync of orion_config."""
    m = _m()
    req_proj = request.get("project_path") if isinstance(request, dict) else None
    proj_ctx = m._resolve_project_context(req_proj)
    resolved_path = proj_ctx.project_path if proj_ctx else m.context_manager.project_path
    if not resolved_path:
        return JSONResponse(
            {"success": False, "error": "No project is set; open a folder first."},
            status_code=400,
        )

    payload = request.get("orion_config") if isinstance(request, dict) else None
    error = validate_orion_config_payload(payload)
    if error:
        return JSONResponse({"success": False, "error": error}, status_code=400)

    cfg_path = os.path.join(resolved_path, ".orion", "orion_config.json")

    async def _apply_cfg():
        on_disk: dict = {}
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8-sig") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    on_disk = loaded
            except (OSError, json.JSONDecodeError) as e:
                return JSONResponse(
                    {
                        "success": False,
                        "error": f"orion_config.json is unreadable/corrupt: {e}",
                    },
                    status_code=400,
                )

        merged = {**on_disk, **payload}

        try:
            m._atomic_write_json(cfg_path, merged, trailing_newline=True)
        except OSError as e:
            return JSONResponse(
                {"success": False, "error": f"could not write orion_config.json: {e}"},
                status_code=500,
            )

        if proj_ctx is not None:
            proj_ctx.orion_config.update(merged)
            if m._is_legacy_active_path(proj_ctx.project_path):
                m.orion_config.update(merged)
            active_cfg = dict(proj_ctx.orion_config)
        else:
            m.orion_config.update(merged)
            active_cfg = dict(m.orion_config)
        print(f"[ORION CONFIG] saved via /config: {sorted(payload)}")
        return {
            "success": True,
            "orion_config": active_cfg,
        }

    if proj_ctx is not None:
        async with proj_ctx.project_lock:
            return await _apply_cfg()
    return await _apply_cfg()


@router.post("/clear-chat")
async def clear_chat(request: ClearChatRequest | None = None):
    m = _m()
    req_proj = request.project_path if request else None
    req_sid = request.session_id if request else None
    proj_ctx, sess_ctx = m._resolve_session_context(req_proj, req_sid)

    if proj_ctx is not None and sess_ctx is not None:
        async with sess_ctx.lock:
            sid = sess_ctx.session_id
            sess_ctx.context_manager.clear_history(persist=True)
            m.SessionState.hapus_checkpoint(proj_ctx.project_path, session_id=sid)
            fresh_state = m.SessionState(session_id=sid)
            sess_ctx.state = fresh_state
            sess_ctx.touch()
            if sid == "default":
                m._project_states.pop(proj_ctx.real_path, None)
        return {
            "success": True,
            "message": "Chat history cleared.",
            "session_id": sid,
        }

    m.context_manager.clear_history(persist=True)
    if m.context_manager.project_path:
        key = os.path.realpath(m.context_manager.project_path)
        m._project_states.pop(key, None)
        m.SessionState.hapus_checkpoint(
            m.context_manager.project_path, session_id="default"
        )
    return {
        "success": True,
        "message": "Chat history cleared.",
        "session_id": "default",
    }
