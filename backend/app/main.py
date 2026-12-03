import os
import sys
from pathlib import Path


def _resolve_stdout_log() -> Path:
    """Decide where every print()/stdout line of the backend goes."""
    env = os.getenv("ORION_STDOUT_LOG")
    if env:
        return Path(env).expanduser()
    try:
        target = (
            Path(__file__).resolve().parents[2] / ".orion" / "logs" / "orion_stdout.log"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    except OSError:
        return Path.home() / "orion_stdout.log"


_STDOUT_LOG_PATH = _resolve_stdout_log()


def _open_stdout_sink(path: Path):
    """Open the stdout sink for ``path`` — rotating since UPDATE-013."""
    try:
        from app.stdout_rotation import RotatingFileWriter
    except ImportError:  # pragma: no cover
        try:
            from stdout_rotation import RotatingFileWriter  # type: ignore[no-redef]
        except ImportError:
            return open(path, "a", encoding="utf-8", buffering=1)
    return RotatingFileWriter(path)


try:
    sys.stdout = _open_stdout_sink(_STDOUT_LOG_PATH)
except OSError:  # pragma: no cover - last resort: historical home location
    _STDOUT_LOG_PATH = Path.home() / "orion_stdout.log"
    sys.stdout = _open_stdout_sink(_STDOUT_LOG_PATH)
sys.stderr = sys.stdout

try:
    from app.stdout_rotation import repoint_handlers as _repoint_handlers

    _repoint_handlers(sys.stderr)
except Exception:  # noqa: BLE001 - logging hygiene must never block boot
    pass

# >>> CRITICAL FIX: load_dotenv() MUST be called HERE, FIRST, BEFORE any
# module below is imported.
from dotenv import load_dotenv

load_dotenv()
# >>> END OF CRITICAL FIX <<<

import asyncio
import json
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

VALIDATE_MAX_DIRS = 20_000

_VALIDATE_PRUNE_EXACT = {
    ".git",
    ".orion",
    ".vscode",
    ".idea",
    ".pytest_cache",
    "node_modules",
    "__pycache__",
    "venv",
    ".venv",
    "env",
    ".env",
    "target",
}


def _validate_dir_pruned(name: str) -> bool:
    """True for folders the duplicate-assets walk must never enter."""
    if name in _VALIDATE_PRUNE_EXACT:
        return True
    low = name.lower()
    if low.startswith(("venv", ".venv")):
        return True
    return ("node_modules" in low) or ("__pycache__" in low)


def validate_project_structure(project_path: str) -> list:
    """Check and report suspicious folder structures (duplicates, junk, etc.)."""
    warnings = []
    visited = 0
    capped = False

    for root, dirs, _files in os.walk(project_path):
        dirs[:] = [d for d in dirs if not _validate_dir_pruned(d)]
        visited += 1
        if visited > VALIDATE_MAX_DIRS:
            capped = True
            dirs[:] = []
            break

        if "assets" in dirs:
            assets_path = os.path.join(root, "assets")
            expected_assets = os.path.join(project_path, "assets")
            if os.path.normpath(assets_path) != os.path.normpath(expected_assets):
                warnings.append(f"⚠️ Duplicate folder detected: {assets_path}")

    if capped:
        warnings.append(
            f"⚠️ STRUCTURE SCAN CAPPED: checked {VALIDATE_MAX_DIRS} folders; "
            "deeper folders were NOT checked for duplicate 'assets' folders. "
            "Inspect them manually if the project really is this large."
        )
    return warnings


from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from app.services import auth, findings_ledger, sse, stream_utils
from app.services import tool_dispatch
from app.services.agent_loop import Deps, aliran_agent, blok_jangkar_tugas
from app.services.session_state import SessionState, normalisasi_session_id
from app.services.tools_schema import TOOLS
from app.services.context_manager import ContextManager
from app.services.dependency_scanner import DependencyScanner
from app.services.llm_router import (
    build_profile_queue,
    get_ai_response,
    model_options,
)
from app.services.tool_executor import ToolExecutor

try:
    from app.services.todo_manager import TodoManager
except Exception as e:
    print(
        f"[ORION STARTUP WARNING] todo_manager.py failed to import ({e}). Todo-list feature disabled."
    )
    TodoManager = None

try:
    from app.services.mcp_manager import MCPManager
except Exception as e:
    print(
        f"[ORION STARTUP WARNING] mcp_manager.py failed to import ({e}). MCP tool-server support disabled."
    )
    MCPManager = None

try:
    from app.services import inbox_manager
except Exception as e:
    print(
        f"[ORION STARTUP WARNING] inbox_manager.py failed to import ({e}). Inbox feature disabled."
    )
    inbox_manager = None


import logging

logging.basicConfig(
    filename=os.path.join(os.path.expanduser("~"), "orion_crash.log"),
    level=logging.INFO,
    format="%(asctime)s %(message)s",
)

try:
    from app.logging_setup import get_logger, setup_logging
except ImportError:  # pragma: no cover
    from logging_setup import get_logger, setup_logging  # type: ignore[no-redef]

try:
    from app import runtime_id
except ImportError:  # pragma: no cover
    import runtime_id  # type: ignore[no-redef]

setup_logging()
logger = get_logger("orion.main")


def _atomic_write_json(
    target_path: str, payload: dict, trailing_newline: bool = False
) -> None:
    """Write JSON atomically using a PID+UUID temp file and os.replace."""
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    tmp_path = f"{target_path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            if trailing_newline:
                f.write("\n")
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Startup & shutdown lifecycle hook."""
    try:
        from app.stdout_rotation import repoint_handlers

        repoint_handlers(sys.stderr)
    except Exception:  # noqa: BLE001
        pass
    _klaim_lama = runtime_id.read_pid_file()
    pid_path = runtime_id.write_pid_file()
    if _klaim_lama["exists"] and _klaim_lama["error"] is None:
        _p = _klaim_lama.get("pid")
        if isinstance(_p, int) and _p != os.getpid():
            if runtime_id.pid_alive(_p):
                print(
                    f"[ORION RUNTIME WARNING] TWIN SUSPECTED: the PID file "
                    f"claimed alive pid {_p} (version "
                    f"{_klaim_lama.get('version')}) while this process "
                    f"({os.getpid()}) booted — two backends raced for this "
                    f"install; only one can hold port 8000. Diagnose: "
                    f"GET /runtime/forensics on the survivor."
                )
            else:
                print(
                    f"[ORION RUNTIME] PID file held dead pid {_p} (unclean "
                    f"previous shutdown); the claim was replaced by this "
                    f"process ({os.getpid()})."
                )
    if pid_path:
        print(f"[ORION RUNTIME] PID file written: {pid_path} (pid={os.getpid()})")
    await auto_restore_project()
    yield
    # >>> P9.0: Stop MCP subprocesses across ALL active ProjectContexts
    stopped_managers = set()
    for _proj_ctx in list(_project_contexts.values()):
        if (
            _proj_ctx.mcp_manager is not None
            and id(_proj_ctx.mcp_manager) not in stopped_managers
        ):
            stopped_managers.add(id(_proj_ctx.mcp_manager))
            await _proj_ctx.mcp_manager.stop_all()
    if mcp_manager is not None and id(mcp_manager) not in stopped_managers:
        await mcp_manager.stop_all()
    runtime_id.clear_pid_file()


app = FastAPI(
    title="Project Orion Backend",
    version=runtime_id.BACKEND_VERSION,
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_origin_regex=r"^vscode-webview://",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def shared_secret_guard(request, call_next):
    if request.method == "OPTIONS" or request.url.path == "/":
        return await call_next(request)
    if auth.request_is_authorized(request.headers):
        return await call_next(request)
    return JSONResponse(
        {"error": "unauthorized: missing or wrong Orion shared token (X-Orion-Token)"},
        status_code=401,
    )


# >>> P9.0: Multi-Window ProjectContext & Multi-Session SessionContext Registry
SESSION_IDLE_TTL_SECONDS = float(os.getenv("ORION_SESSION_IDLE_TTL", "1800"))
MAX_CACHED_SESSIONS_PER_PROJECT = int(os.getenv("ORION_MAX_CACHED_SESSIONS", "32"))


@dataclass
class SessionContext:
    """Isolated per-(project_path, session_id) runtime container."""

    session_id: str
    context_manager: ContextManager
    todo_manager: object | None
    state: SessionState
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_accessed: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.last_accessed = time.monotonic()
        self.state.sentuh_aktivitas()


@dataclass
class ProjectContext:
    """Isolated per-project runtime container (Multi-Window safe)."""

    project_path: str
    real_path: str
    project_map: str = ""
    orion_config: dict = field(default_factory=lambda: {"max_iterations": 20})
    tool_executor: object | None = None
    mcp_manager: object | None = None
    project_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sessions: dict[str, SessionContext] = field(default_factory=dict)

    def get_or_create_session(
        self, session_id: str | None = "default"
    ) -> SessionContext:
        sid = normalisasi_session_id(session_id)
        self.evict_idle_sessions()
        sess = self.sessions.get(sid)
        if sess is None:
            cm = ContextManager(self.project_path, session_id=sid)
            cm.set_project_map(self.project_map)
            tm = TodoManager(self.project_path, session_id=sid) if TodoManager else None
            st = SessionState.muat_checkpoint(self.project_path, session_id=sid)
            sess = SessionContext(
                session_id=sid,
                context_manager=cm,
                todo_manager=tm,
                state=st,
            )
            self.sessions[sid] = sess
        else:
            sess.context_manager.set_project_map(self.project_map)
        sess.touch()
        return sess

    def evict_idle_sessions(
        self,
        now: float | None = None,
        ttl: float | None = None,
        max_sessions: int | None = None,
    ) -> list[str]:
        """Evict idle non-'default' unlocked sessions from RAM after persisting checkpoint."""
        current = time.monotonic() if now is None else now
        effective_ttl = SESSION_IDLE_TTL_SECONDS if ttl is None else ttl
        effective_max = (
            MAX_CACHED_SESSIONS_PER_PROJECT if max_sessions is None else max_sessions
        )
        evicted: list[str] = []

        # 1. TTL-based eviction
        for sid, sess in list(self.sessions.items()):
            if sid == "default" or sess.lock.locked():
                continue
            if (current - sess.last_accessed) > effective_ttl:
                sess.state.simpan_checkpoint(self.project_path)
                self.sessions.pop(sid, None)
                evicted.append(sid)

        # 2. Capacity-based LRU eviction if still over max_sessions
        if len(self.sessions) > effective_max:
            candidates = [
                (sess.last_accessed, sid, sess)
                for sid, sess in self.sessions.items()
                if sid != "default" and not sess.lock.locked()
            ]
            candidates.sort(key=lambda item: item[0])
            while len(self.sessions) > effective_max and candidates:
                _, sid, sess = candidates.pop(0)
                sess.state.simpan_checkpoint(self.project_path)
                self.sessions.pop(sid, None)
                evicted.append(sid)

        return evicted


_project_contexts: dict[str, ProjectContext] = {}
_active_project_path: str | None = None

# Legacy module-level references (kept in sync with active project + 'default' session
# for 100% backward compatibility with older tests and callers).
context_manager = ContextManager()
tool_executor = None
todo_manager = TodoManager() if TodoManager else None
mcp_manager = MCPManager() if MCPManager else None
orion_config = {"max_iterations": 20}

_synced_context_manager = context_manager
_synced_tool_executor = tool_executor
_synced_todo_manager = todo_manager
_synced_mcp_manager = mcp_manager
_synced_orion_config = orion_config

LAST_PROJECT_FILE = os.path.join(os.path.expanduser("~"), ".orion_last_project.json")

_project_states: dict[str, SessionState] = {}
_project_locks: dict[str, asyncio.Lock] = {}


def _get_or_create_project_context(project_path: str) -> ProjectContext:
    real_key = os.path.realpath(project_path)
    ctx = _project_contexts.get(real_key)
    if ctx is None:
        ctx = ProjectContext(
            project_path=project_path,
            real_path=real_key,
            orion_config={"max_iterations": 20},
            mcp_manager=MCPManager() if MCPManager else None,
        )
        _project_contexts[real_key] = ctx
    else:
        ctx.project_path = project_path
    return ctx


def _sync_legacy_globals(proj_ctx: ProjectContext) -> SessionContext:
    """Keep legacy module-level globals synced to the active project & 'default' session."""
    global _active_project_path, context_manager, tool_executor, todo_manager
    global mcp_manager, orion_config
    global _synced_context_manager, _synced_tool_executor, _synced_todo_manager
    global _synced_mcp_manager, _synced_orion_config

    _active_project_path = proj_ctx.project_path
    default_sess = proj_ctx.get_or_create_session("default")

    context_manager = default_sess.context_manager
    tool_executor = proj_ctx.tool_executor
    todo_manager = default_sess.todo_manager
    mcp_manager = proj_ctx.mcp_manager
    orion_config = proj_ctx.orion_config

    _synced_context_manager = context_manager
    _synced_tool_executor = tool_executor
    _synced_todo_manager = todo_manager
    _synced_mcp_manager = mcp_manager
    _synced_orion_config = orion_config

    _project_states[proj_ctx.real_path] = default_sess.state
    _project_locks[proj_ctx.real_path] = default_sess.lock
    return default_sess


def _is_legacy_active_path(project_path: str) -> bool:
    """True when project_path corresponds to the active legacy single-window project."""
    cm_path = (
        getattr(context_manager, "project_path", None)
        if context_manager is not None
        else None
    )
    if cm_path and os.path.realpath(cm_path) == os.path.realpath(project_path):
        return True
    if _active_project_path is None:
        return True
    return os.path.realpath(project_path) == os.path.realpath(_active_project_path)


def _resolve_project_context(project_path: str | None = None) -> ProjectContext | None:
    """Resolve explicit project_path or fall back strictly to context_manager.project_path."""
    target = project_path
    if target is None:
        if context_manager is not None and getattr(
            context_manager, "project_path", None
        ):
            target = context_manager.project_path
    if not target:
        return None

    real_key = os.path.realpath(target)
    ctx = _project_contexts.get(real_key)
    if ctx is None:
        if not os.path.isdir(target):
            return None
        ctx = _get_or_create_project_context(target)
        if os.path.isfile(os.path.join(target, ".orion", "orion_config.json")):
            load_orion_config(target, target_config=ctx.orion_config)

    # Honor direct monkeypatching on module globals in legacy tests
    is_legacy_active = project_path is None or (
        context_manager is not None
        and getattr(context_manager, "project_path", None)
        and os.path.realpath(context_manager.project_path) == real_key
    )
    if is_legacy_active:
        if tool_executor is not _synced_tool_executor:
            ctx.tool_executor = tool_executor
        elif ctx.tool_executor is None and os.path.isdir(target):
            ctx.tool_executor = ToolExecutor(target)

        if mcp_manager is not _synced_mcp_manager:
            ctx.mcp_manager = mcp_manager

        if orion_config is not _synced_orion_config and isinstance(orion_config, dict):
            ctx.orion_config = orion_config

        if (
            context_manager is not _synced_context_manager
            and getattr(context_manager, "project_map", "")
            and not ctx.project_map
        ):
            ctx.project_map = context_manager.project_map

    return ctx


def _resolve_session_context(
    project_path: str | None = None, session_id: str | None = None
) -> tuple[ProjectContext | None, SessionContext | None]:
    """Resolve both ProjectContext and SessionContext for (project_path, session_id)."""
    proj_ctx = _resolve_project_context(project_path)
    if proj_ctx is None:
        return None, None

    sid = normalisasi_session_id(session_id)
    sess_ctx = proj_ctx.get_or_create_session(sid)

    if sid == "default":
        if proj_ctx.real_path in _project_states:
            sess_ctx.state = _project_states[proj_ctx.real_path]
        else:
            sess_ctx.state = SessionState.muat_checkpoint(
                proj_ctx.project_path, session_id="default"
            )
            _project_states[proj_ctx.real_path] = sess_ctx.state

        if proj_ctx.real_path in _project_locks:
            sess_ctx.lock = _project_locks[proj_ctx.real_path]
        else:
            _project_locks[proj_ctx.real_path] = sess_ctx.lock

    is_legacy_default = sid == "default" and (
        project_path is None
        or (
            context_manager is not None
            and getattr(context_manager, "project_path", None)
            and os.path.realpath(context_manager.project_path) == proj_ctx.real_path
        )
    )
    if is_legacy_default:
        if (
            context_manager is not _synced_context_manager
            and context_manager is not None
        ):
            sess_ctx.context_manager = context_manager
        if todo_manager is not _synced_todo_manager:
            sess_ctx.todo_manager = todo_manager

    sess_ctx.touch()
    return proj_ctx, sess_ctx


def _get_project_lock(
    project_path: str, session_id: str | None = "default"
) -> asyncio.Lock:
    proj_ctx, sess_ctx = _resolve_session_context(project_path, session_id)
    if sess_ctx is not None:
        return sess_ctx.lock
    key = os.path.realpath(project_path)
    lock = _project_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _project_locks[key] = lock
    return lock


def _get_or_restore_state(
    project_path: str, pending_image=None, session_id: str | None = "default"
) -> SessionState:
    sid = normalisasi_session_id(session_id)
    real_key = os.path.realpath(project_path)
    existing_proj = _project_contexts.get(real_key)
    if sid == "default":
        already_active = real_key in _project_states
    else:
        already_active = existing_proj is not None and sid in existing_proj.sessions

    _, sess_ctx = _resolve_session_context(project_path, sid)
    if sess_ctx is not None:
        state = sess_ctx.state
        if already_active:
            state.reset_per_turn()
        state.pending_image = pending_image
        return state

    state = _project_states.get(real_key)
    if state is None:
        state = SessionState.muat_checkpoint(project_path, session_id=sid)
        _project_states[real_key] = state
    else:
        state.reset_per_turn()
    state.pending_image = pending_image
    return state


def save_last_project(path: str):
    """Save the last project path to disk."""
    try:
        _atomic_write_json(LAST_PROJECT_FILE, {"path": path})
        print(f"[ORION PERSIST] Project path saved to {LAST_PROJECT_FILE}")
    except Exception as e:
        print(f"[ORION PERSIST WARNING] Failed to save last project: {e}")


def load_last_project():
    """Load the last project path from disk."""
    try:
        if os.path.exists(LAST_PROJECT_FILE):
            with open(LAST_PROJECT_FILE, "r", encoding="utf-8") as f:
                return json.load(f).get("path")
    except Exception as e:
        print(f"[ORION PERSIST WARNING] Failed to load last project: {e}")
    return None


def load_orion_config(project_path: str, target_config: dict | None = None) -> dict:
    """Read or create the default config file at .orion/orion_config.json."""
    global orion_config
    config_path = os.path.join(project_path, ".orion", "orion_config.json")
    base_cfg = target_config if target_config is not None else {"max_iterations": 20}

    print(f"[ORION CONFIG DEBUG] Attempting to read config from: {config_path}")

    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8-sig") as f:
                loaded_config = json.load(f)
                merged = {**base_cfg, **loaded_config}
                if target_config is not None:
                    target_config.clear()
                    target_config.update(merged)
                if target_config is None or _is_legacy_active_path(project_path):
                    orion_config = (
                        target_config if target_config is not None else merged
                    )
                print(f"[ORION CONFIG] ✅ Loaded successfully: {merged}")
                print(
                    f"[ORION CONFIG] max_iterations value: {merged.get('max_iterations')}"
                )
                return target_config if target_config is not None else merged
        except Exception as e:
            print(
                f"[ORION CONFIG WARNING] Failed to read config, using defaults. Error: {e}"
            )
            return base_cfg
    else:
        default_config = _config_defaults()
        try:
            _atomic_write_json(config_path, default_config)
            if target_config is not None:
                target_config.clear()
                target_config.update(default_config)
            if (
                target_config is None
                or _active_project_path is None
                or os.path.realpath(project_path)
                == os.path.realpath(_active_project_path)
            ):
                orion_config = (
                    target_config if target_config is not None else default_config
                )
            print(f"[ORION CONFIG] Default config file created at {config_path}")
            return target_config if target_config is not None else default_config
        except Exception as e:
            print(f"[ORION CONFIG WARNING] Failed to create config file: {e}")
            return base_cfg


def periksa_konsistensi_tools() -> None:
    """Compare the TOOLS schema against the dispatch list. Log a warning when they diverge."""
    dideklarasikan = set()
    for t in TOOLS:
        nama = (t.get("function") or {}).get("name")
        if nama:
            dideklarasikan.add(nama)

    mati = dideklarasikan - tool_dispatch.NAMA_TOOL_AKTIF
    berlebih = tool_dispatch.NAMA_TOOL_AKTIF - dideklarasikan

    if mati:
        logger.error(
            "[TOOLS] %d tools DECLARED but have NO dispatch branch in /chat: %s. "
            "The model will always receive 'tool is NOT AVAILABLE'. "
            "Add an `elif func_name == ...` branch in generate_stream().",
            len(mati),
            sorted(mati),
        )
    if berlebih:
        logger.warning(
            "[TOOLS] %d tools have dispatch but are NOT declared in the TOOLS schema: %s. "
            "The model will never call them.",
            len(berlebih),
            sorted(berlebih),
        )
    if not mati and not berlebih:
        logger.info(
            "[TOOLS] Consistent: %d tools declared & dispatched.", len(dideklarasikan)
        )


periksa_konsistensi_tools()


from app.routers.projects import (
    McpConfigRequest,
    ProjectPathRequest,
    _semantic_indexing_projects,
    _trigger_semantic_auto_index,
    health,
    mcp_config,
    mcp_status,
    root,
    router as projects_router,
    runtime_forensics,
    set_project,
)

app.include_router(projects_router)


SUBAGENT_ROLE_KEYS = ("explorer", "verifier", "workers")
PROFILE_GROUP_PATTERN = re.compile(r"^(gemini|provider_[1-9][0-9]?|fallback)$")


from app.routers.models import (
    ModelsConfigRequest,
    ModelsTestRequest,
    _orion_config_path,
    _sanitize_profile_error,
    models_config_route,
    models_options_route,
    models_test_route,
    router as models_router,
    validate_subagent_models,
)

app.include_router(models_router)


from app.routers.sessions import (
    CONFIG_BOOLEANS,
    CONFIG_OTHER,
    CONFIG_RANGES,
    ClearChatRequest,
    _config_defaults,
    _env_summary,
    clear_chat,
    get_config,
    post_config,
    router as sessions_router,
    validate_orion_config_payload,
)

app.include_router(sessions_router)


async def auto_restore_project():
    """Auto-restore the last project when the backend starts up."""
    auth.get_shared_token()
    print(
        f"[ORION AUTH] Shared token file: {auth.token_file_path()} — "
        "X-Orion-Token required on all routes except GET /"
    )
    last_path = load_last_project()
    if last_path and os.path.isdir(last_path):
        print(f"[ORION STARTUP] 🔄 Auto-restoring previous project: {last_path}")
        proj_ctx = _get_or_create_project_context(last_path)
        proj_ctx.tool_executor = ToolExecutor(last_path)
        default_sess = proj_ctx.get_or_create_session("default")
        default_sess.context_manager.set_project_path(last_path, session_id="default")
        if default_sess.todo_manager:
            default_sess.todo_manager.set_project_path(last_path, session_id="default")
        load_orion_config(last_path, target_config=proj_ctx.orion_config)
        _sync_legacy_globals(proj_ctx)
        if proj_ctx.mcp_manager is not None:
            try:
                _ringkasan_mcp = await proj_ctx.mcp_manager.start_all(last_path)
                for _w in _ringkasan_mcp.get("warnings", []):
                    print(f"[ORION MCP WARNING] {_w}")
            except Exception as e:
                print(f"[ORION MCP WARNING] MCP startup skipped: {e}")
        asyncio.create_task(
            _trigger_semantic_auto_index("auto-restore", proj_ctx=proj_ctx)
        )
        print("[ORION STARTUP] ✅ Project restored successfully. Tool executor ready.")
    else:
        print("[ORION STARTUP] No previous project found. Waiting for /set-project...")


from app.routers.chat import (
    ChatRequest,
    TerminalRequest,
    chat_with_orion,
    execute_approved_terminal,
    get_performance,
    router as chat_router,
)

app.include_router(chat_router)
