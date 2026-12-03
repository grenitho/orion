"""Project lifecycle, health/forensics, and MCP endpoints."""

from __future__ import annotations

import asyncio
import os
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter()


class ProjectPathRequest(BaseModel):
    path: str


class McpConfigRequest(BaseModel):
    op: str
    name: str | None = None
    spec: dict | None = None
    disabled: bool | None = None
    servers: dict | None = None
    keep_env: bool | None = None
    enabled: bool | None = None
    project_path: str | None = None


def _m():
    from app import main as _main
    return _main


@router.get("/")
async def root():
    m = _m()
    return {
        "status": "Orion Backend is running!",
        "version": m.runtime_id.BACKEND_VERSION,
    }


@router.get("/health")
async def health(project_path: str | None = None):
    m = _m()
    proj_ctx = m._resolve_project_context(project_path)
    resolved_path = proj_ctx.project_path if proj_ctx else m.context_manager.project_path
    active_mcp = proj_ctx.mcp_manager if proj_ctx else m.mcp_manager

    payload = m.runtime_id.health_payload(resolved_path)
    if active_mcp is not None:
        payload.update(active_mcp.health_fields())
    return payload


@router.get("/runtime/forensics")
async def runtime_forensics(project_path: str | None = None):
    m = _m()
    proj_ctx = m._resolve_project_context(project_path)
    resolved_path = proj_ctx.project_path if proj_ctx else m.context_manager.project_path
    return m.runtime_id.forensics_payload(resolved_path)


@router.get("/mcp/status")
async def mcp_status(project_path: str | None = None):
    m = _m()
    proj_ctx = m._resolve_project_context(project_path)
    active_mcp = proj_ctx.mcp_manager if proj_ctx else m.mcp_manager
    if active_mcp is None:
        return JSONResponse(
            {"error": "MCP support is unavailable in this backend"},
            status_code=503,
        )
    return active_mcp.status_detail()


@router.post("/mcp/config")
async def mcp_config(request: McpConfigRequest):
    m = _m()
    proj_ctx = m._resolve_project_context(request.project_path)
    active_mcp = proj_ctx.mcp_manager if proj_ctx else m.mcp_manager
    if active_mcp is None:
        return JSONResponse(
            {"error": "MCP support is unavailable in this backend"},
            status_code=503,
        )
    op_payload = {
        "name": request.name,
        "spec": request.spec,
        "disabled": request.disabled,
        "servers": request.servers,
        "keep_env": request.keep_env,
        "enabled": request.enabled,
    }
    if proj_ctx is not None:
        async with proj_ctx.project_lock:
            result = await active_mcp.apply_config_op(request.op, op_payload)
            if (
                result["success"]
                and request.op == "master_switch"
                and isinstance(request.enabled, bool)
            ):
                proj_ctx.orion_config["mcp_enabled"] = request.enabled
    else:
        result = await active_mcp.apply_config_op(request.op, op_payload)
    if not result["success"]:
        return JSONResponse(result, status_code=400)
    return result


_semantic_indexing_projects: set[str] = set()


async def _trigger_semantic_auto_index(
    reason: str = "set-project", proj_ctx=None
):
    m = _m()
    cfg = proj_ctx.orion_config if proj_ctx is not None else m.orion_config
    if not cfg.get("semantic_auto_index", True):
        return
    executor = proj_ctx.tool_executor if proj_ctx is not None else m.tool_executor
    if executor is None:
        return
    proj_key = os.path.realpath(executor.project_path)
    if proj_key in m._semantic_indexing_projects:
        return
    m._semantic_indexing_projects.add(proj_key)
    try:
        await asyncio.sleep(5)
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(None, executor.index_semantic_search)
        m.logger.info("[SEMANTIC AUTO-INDEX] (%s) selesai: %s", reason, str(res)[:120])
    except Exception as e:
        m.logger.warning("[SEMANTIC AUTO-INDEX] (%s) gagal: %s", reason, e)
    finally:
        m._semantic_indexing_projects.discard(proj_key)


@router.post("/set-project")
async def set_project(request: ProjectPathRequest):
    m = _m()
    if not os.path.isdir(request.path):
        return {"success": False, "error": "Folder not found."}

    proj_ctx = m._get_or_create_project_context(request.path)

    async with proj_ctx.project_lock:
        structure_warnings = m.validate_project_structure(request.path)

        proj_ctx.tool_executor = m.ToolExecutor(request.path)
        try:
            if hasattr(proj_ctx.tool_executor, "_semantic_engine"):
                proj_ctx.tool_executor._semantic_engine = None
        except Exception:
            pass

        default_sess = proj_ctx.get_or_create_session("default")
        default_sess.context_manager.set_project_path(
            request.path, session_id="default"
        )
        default_sess.state = m.SessionState.muat_checkpoint(
            request.path, session_id="default"
        )
        if default_sess.todo_manager:
            default_sess.todo_manager.set_project_path(
                request.path, session_id="default"
            )

        m.save_last_project(request.path)

        orion_dir = os.path.join(request.path, ".orion")
        if not os.path.exists(orion_dir):
            os.makedirs(orion_dir)
            print(f"[ORION INIT] Creating .orion/ folder at {orion_dir}")

            default_files = {
                "master_context.md": "# Master Context\n\nProject: [Project Name]\nVersion: 0.1\nTechnology: \n",
                "decision_log.md": "# Decision Log\n\nNo architecture decisions yet.\n",
                "coding_rules.md": "# Coding Rules\n\nNo coding rules yet.\n",
                "current_sprint.md": "# Current Sprint\n\nSprint: Initialization\nStatus: Just started\n",
            }
            for filename, content in default_files.items():
                file_path = os.path.join(orion_dir, filename)
                with open(file_path, "w", encoding="utf-8") as f:
                    f.write(content)

        try:
            scanner = m.DependencyScanner(request.path)
            scan_result = scanner.scan()
            print(
                f"[ORION INIT] Dependency Map generated. Total {scan_result['total_files']} files scanned."
            )

            map_lines = [f"📁 {path}" for path in scan_result["files"].keys()]
            project_map_str = "Project Structure:\n" + "\n".join(map_lines)
            if scan_result.get("truncated"):
                note = (
                    f"⚠️ PROJECT MAP TRUNCATED: showing {scan_result['total_files']} files "
                    f"(scanner cap {scan_result.get('file_cap')}). The project contains more "
                    "scannable files than Orion maps at once; explore beyond this list with "
                    "search_code / read_file_range instead of assuming the map is complete."
                )
                project_map_str = note + "\n" + project_map_str
                structure_warnings.append(note)
                print(f"[SCANNER WARNING] {note}")
            proj_ctx.project_map = project_map_str
            for _s in proj_ctx.sessions.values():
                _s.context_manager.set_project_map(project_map_str)

        except Exception as e:
            print(f"[ORION INIT WARNING] Failed to generate Dependency Map: {e}")
            proj_ctx.project_map = "Project Structure: Scan failed."
            for _s in proj_ctx.sessions.values():
                _s.context_manager.set_project_map(proj_ctx.project_map)

        m.load_orion_config(request.path, target_config=proj_ctx.orion_config)
        m._sync_legacy_globals(proj_ctx)

        mcp_summary = None
        if proj_ctx.mcp_manager is not None:
            mcp_summary = await proj_ctx.mcp_manager.start_all(request.path)
            for _w in mcp_summary.get("warnings", []):
                print(f"[ORION MCP WARNING] {_w}")
            for _srv in mcp_summary.get("servers", []):
                if _srv.get("status") == "ok":
                    print(
                        f"[ORION MCP] server '{_srv['name']}' ready with {_srv['tools']} tool(s)"
                    )
                elif _srv.get("status") == "error":
                    print(
                        f"[ORION MCP] server '{_srv['name']}' FAILED to start: {_srv.get('error')}"
                    )

        asyncio.create_task(
            m._trigger_semantic_auto_index("set-project", proj_ctx=proj_ctx)
        )
        return {
            "success": True,
            "message": "Project scanned successfully.",
            "project_map_preview": proj_ctx.project_map[:500] + "...",
            "structure_warnings": structure_warnings,
            "mcp": mcp_summary,
        }
