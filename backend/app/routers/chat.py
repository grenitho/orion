"""Chat SSE streaming, terminal approval execution, and performance metrics endpoints."""

from __future__ import annotations

import asyncio
import json
import os
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

router = APIRouter()


class ChatRequest(BaseModel):
    message: str
    attachments: list = []
    editor: dict = {}
    project_path: str | None = None
    session_id: str | None = None


class TerminalRequest(BaseModel):
    command: str
    project_path: str | None = None
    session_id: str | None = None


def _m():
    from app import main as _main
    return _main


@router.post("/chat")
async def chat_with_orion(request: ChatRequest):
    m = _m()
    proj_ctx, sess_ctx = m._resolve_session_context(
        request.project_path, request.session_id
    )
    active_cm = sess_ctx.context_manager if sess_ctx else m.context_manager
    active_executor = proj_ctx.tool_executor if proj_ctx else m.tool_executor
    active_map = (proj_ctx.project_map if proj_ctx else "") or getattr(
        active_cm, "project_map", ""
    )

    if (
        not active_map
        or active_executor is None
        or proj_ctx is None
        or sess_ctx is None
    ):

        async def error_gen():
            yield m.sse.ev("error", text="Please set a project first.")

        return StreamingResponse(
            m.stream_utils.jamin_done(error_gen(), logger=m.logger),
            media_type="text/event-stream",
        )

    from app.services.attachments import build_user_content, describe_attachments

    _lamp_desc = describe_attachments(request.attachments)
    _content_parts, _riwayat_text = build_user_content(
        request.message,
        request.attachments,
        project_path=proj_ctx.project_path,
    )
    if _lamp_desc:
        m.logger.info("[ATTACHMENT] %s", _lamp_desc)

    async def generate_stream():
        proj_path = proj_ctx.project_path
        sid = sess_ctx.session_id

        async with sess_ctx.lock:
            sess_ctx.touch()
            state = sess_ctx.state
            state.reset_per_turn()
            state.ada_chat_sesi = True
            if request.attachments:
                from app.services.attachments import _normalkan, nama_aman_referensi
                for _item in request.attachments:
                    _norm = _normalkan(_item)
                    if _norm and _norm.get("nama"):
                        state.lampiran_sesi_aktif.add(nama_aman_referensi(_norm["nama"]))
            state.pending_image = (
                _content_parts if isinstance(_content_parts, list) else None
            )

            if m.inbox_manager is not None:
                _inbox = m.inbox_manager.ingest(proj_path, proj_ctx.orion_config)
                _inbox_desc = m.inbox_manager.describe(_inbox)
                _inbox_block = m.inbox_manager.context_block(_inbox)
            else:
                _inbox, _inbox_desc, _inbox_block = {"names": [], "images": []}, "", ""

            _inbox_riwayat = "".join(
                f"\n[INBOX FILE: {_n} — processed this turn; archived copy under "
                ".orion/inbox/archive/]"
                for _n in _inbox.get("names", [])
            )
            if _inbox.get("names"):
                m.logger.info("[INBOX] %s", _inbox_desc)
                for _w in _inbox.get("warnings", []):
                    m.logger.warning("[INBOX] %s", _w)

            if _inbox.get("images"):
                _bagian = (
                    list(state.pending_image)
                    if isinstance(state.pending_image, list)
                    else []
                )
                if not _bagian:
                    _bagian = [{"type": "text", "text": "(see attached images)"}]
                if not any(
                    isinstance(_p, dict) and _p.get("type") == "text" for _p in _bagian
                ):
                    _bagian.insert(
                        0,
                        {
                            "type": "text",
                            "text": (_riwayat_text + _inbox_riwayat)
                            or "(see the inbox images)",
                        },
                    )
                for _nama, _mime, _b64 in _inbox["images"]:
                    _bagian.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{_mime};base64,{_b64}"},
                        }
                    )
                state.pending_image = _bagian

            sess_cm = sess_ctx.context_manager
            sess_tm = sess_ctx.todo_manager
            sess_cm.add_message("user", _riwayat_text + _inbox_riwayat)

            _editor_ctx = request.editor if isinstance(request.editor, dict) else {}
            _editor_block = ""

            _aktif = str(_editor_ctx.get("activeFile") or "")
            if _aktif and not _aktif.startswith(".."):
                _editor_block += f"\n\nFILE THE USER CURRENTLY HAS OPEN: {_aktif}"

            _sel = str(_editor_ctx.get("selection") or "")
            if _sel:
                _editor_block += f"\n\nTEXT THE USER CURRENTLY HAS SELECTED IN THAT FILE:\n```\n{_sel[:4000]}\n```"

            _diags = _editor_ctx.get("diagnostics") or []
            if isinstance(_diags, list) and _diags:
                _editor_block += (
                    "\n\nLATEST DIAGNOSTICS FROM VS CODE (Problems panel). "
                    "These are FACTS about the current state of the code, more accurate than your guesses:\n"
                    + "\n".join(str(d) for d in _diags[:30])
                    + "\n\nRULE: if you just changed a file and the list above "
                    "mentions an ERROR in that file, your change is BROKEN or incomplete. "
                    "Fix it first until the error is gone BEFORE reporting the task complete. "
                    "If the error is in a file you did not touch, mention it to the user as a finding, "
                    "do not silently ignore it."
                )

            _prev_changed = getattr(state, "_checkpoint_file_terakhir", []) or []
            _resume_block = ""
            if _prev_changed or state.analyzed_files:
                _parts_cp = ["\n\n[SESSION CHECKPOINT — PRESERVED ACROSS PAUSE]"]
                if _prev_changed:
                    _parts_cp.append(
                        "Files already written/edited in the previous turn (do NOT redo unless fixing an error): "
                        + ", ".join(_prev_changed[-15:])
                    )
                if state.analyzed_files:
                    _parts_cp.append(
                        f"Files already read in this session ({len(state.analyzed_files)} total, e.g. "
                        + ", ".join(sorted(state.analyzed_files)[:10])
                        + ") — skip re-reading unchanged files."
                    )
                _resume_block = "\n".join(_parts_cp)

            current_map = (
                proj_ctx.project_map
                or getattr(sess_cm, "project_map", "")
                or active_map
            )
            from app.services.project_facts import ringkasan_konstitusi_proyek

            _konstitusi_proyek = ringkasan_konstitusi_proyek(proj_path)
            _blok_konstitusi = (
                f"\n\nProject rules & active milestone status (follow strictly):\n{_konstitusi_proyek}"
                if _konstitusi_proyek
                else ""
            )
            context_message = {
                "role": "user",
                "content": f"Current project structure:\n{current_map}"
                + _blok_konstitusi
                + _editor_block
                + _inbox_block
                + m.findings_ledger.blok_konteks(proj_path)
                + m.blok_jangkar_tugas(
                    sess_cm.get_history(),
                    sess_tm,
                    state.utang_verifikasi_terbuka(),
                )
                + _resume_block,
            }

            deps = m.Deps(
                context_manager=sess_cm,
                todo_manager=sess_tm,
                tool_executor=proj_ctx.tool_executor,
                llm_call=m.get_ai_response,
                kirim_status=lambda teks: m.sse.ev("status", text=teks),
                config=proj_ctx.orion_config,
                logger=m.logger,
                context_message=context_message,
                lampiran_desc=_lamp_desc,
                mcp=proj_ctx.mcp_manager,
                inbox_desc=_inbox_desc,
            )

            try:
                async for potongan in m.stream_utils.jamin_done(
                    m.aliran_agent(state, deps), logger=m.logger
                ):
                    yield potongan
            finally:
                state._checkpoint_file_terakhir = list(state.files_changed_this_turn)[
                    -30:
                ]
                state.simpan_checkpoint(proj_path, session_id=sid)
                sess_ctx.touch()

    return StreamingResponse(generate_stream(), media_type="text/event-stream")


@router.post("/execute-terminal")
async def execute_approved_terminal(request: TerminalRequest):
    """Dedicated endpoint for executing a command the user already approved."""
    m = _m()
    proj_ctx, sess_ctx = m._resolve_session_context(
        request.project_path, request.session_id
    )
    active_executor = proj_ctx.tool_executor if proj_ctx else m.tool_executor
    if active_executor is None:
        return {"success": False, "output": "Tool executor not initialized."}

    async def _run_and_record():
        loop = asyncio.get_running_loop()
        output = await loop.run_in_executor(
            None, lambda: active_executor.run_terminal(command=request.command)
        )

        active_cm = sess_ctx.context_manager if sess_ctx else m.context_manager
        history = active_cm.get_history()
        for i in range(len(history) - 1, -1, -1):
            msg = history[i]
            if msg.get("role") == "tool" and "[AWAITING CONFIRMATION]" in msg.get(
                "content", ""
            ):
                history[i]["content"] = output
                print(
                    f"[ORION] Dangerous command executed. Tool call ID {msg.get('tool_call_id')} updated."
                )
                if hasattr(active_cm, "save_history"):
                    active_cm.save_history()
                break
        if sess_ctx is not None:
            sess_ctx.touch()
        return {"success": True, "output": output}

    if sess_ctx is not None:
        async with sess_ctx.lock:
            return await _run_and_record()
    return await _run_and_record()


@router.get("/performance")
async def get_performance(project_path: str | None = None):
    """Read and compute statistics from performance_log.jsonl."""
    m = _m()
    proj_ctx = m._resolve_project_context(project_path)
    active_executor = proj_ctx.tool_executor if proj_ctx else m.tool_executor
    if active_executor is None:
        return {"error": "Project not set yet."}

    log_file = os.path.join(
        active_executor.project_path, ".orion", "performance_log.jsonl"
    )

    if not os.path.exists(log_file):
        return {
            "summary": {
                "total_requests": 0,
                "total_cost_usd": 0,
                "avg_response_time_ms": 0,
            },
            "recent_logs": [],
        }

    logs = []
    total_cost = 0.0
    total_duration = 0.0
    success_count = 0
    error_count = 0

    try:
        with open(log_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        entry = json.loads(line)
                        logs.append(entry)
                        total_cost += entry.get("estimated_cost_usd", 0)
                        total_duration += entry.get("duration_ms", 0)
                        if entry.get("status") == "success":
                            success_count += 1
                        else:
                            error_count += 1
                    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                        continue
    except OSError as e:
        return {"error": f"Failed to read log: {e!s}"}

    total_requests = len(logs)
    avg_duration = total_duration / total_requests if total_requests > 0 else 0

    return {
        "summary": {
            "total_requests": total_requests,
            "total_input_tokens": sum(l.get("input_tokens", 0) for l in logs),
            "total_cached_tokens": sum(l.get("cached_tokens", 0) for l in logs),
            "total_output_tokens": sum(l.get("output_tokens", 0) for l in logs),
            "total_cost_usd": round(total_cost, 6),
            "avg_response_time_ms": round(avg_duration, 2),
            "success_count": success_count,
            "error_count": error_count,
        },
        "recent_logs": logs[-10:],
    }
