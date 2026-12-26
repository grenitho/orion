"""
subagent_manager.py — Orion's sub-agent orchestration (UPDATE-016)
===================================================================
Closes the MCP phase: the main agent loop can delegate bounded work to
internal sub-agents. Three roles, one level deep, summaries only:

- ``explorer``  read-only investigation; returns ONE condensed findings
    report instead of dragging dozens of file reads through the main
    context window;
- ``verifier``  post-edit critic; runs the real verification tools
    (verify_code/verify_html/run_tests/git_diff/…) and returns a verdict
    plus a concrete defect list — the honesty philosophy of the claim gate
    applied by a second pair of eyes;
- ``worker``    parallel executors for independent multi-file tasks; each
    worker's WRITE scope is an explicit disjoint file list checked BEFORE
    any subprocess/LLM work starts, and re-checked on every write.

Hard rules (v1, all unit-tested):
- depth 1 — a sub-agent has no delegation tools, so it cannot spawn;
- a sub-agent never talks to the user (no ask_user, no confirm_terminal,
    no run_terminal: dangerous commands stay exclusively in the main loop
    where the approval modal lives);
- sub-agent history is an in-memory MiniContext — session_history.json is
    never touched by a sub-run;
- budgets: ``subagent_max_per_turn`` delegations per /chat turn (counted
    in SessionState), ``subagent_max_iterations`` LLM rounds per sub-run,
    ``subagent_workers_max`` parallel workers per delegation;
- NOTHING here raises into the agent loop: every failure (budget, scope
    overlap, dead model, tool crash) becomes an informative
    ``[SUBAGENT ...]`` string, exactly like the MCP failure contract.

Visibility: the agent loop emits frozen 'status' frames around each
delegation (🤖 Sub-agent …); the full report arrives as the ordinary tool
result string, so the seven-event SSE contract is untouched.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from app.services import findings_ledger, project_facts
from app.services.perf_log import log_performance
from app.services.prompt_cache import ekstrak_cached_tokens
from app.services.tools_schema import TOOLS

# --------------------------------------------------------------------------
# Roles, tool allowances, prompts
# --------------------------------------------------------------------------
EXPLORER = "explorer"
VERIFIER = "verifier"
WORKER = "worker"

READ_TOOLS = frozenset(
    {
        "list_files",
        "read_file",
        "read_file_range",
        "search_code",
        "read_json_path",
    }
)
VERIFY_TOOLS = READ_TOOLS | {
    "verify_code",
    "verify_html",
    "verify_e2e",
    "run_tests",
    "git_diff",
    "git_status",
}
WORKER_TOOLS = READ_TOOLS | {"write_file", "edit_file"}

ROLE_TOOLSETS = {EXPLORER: READ_TOOLS, VERIFIER: VERIFY_TOOLS, WORKER: WORKER_TOOLS}

# >>> UPDATE-017: shared closing sentence for every role prompt. The main
# loop's completion-claim gate (ORION-17b) reacts to claim words in the MAIN
# agent's reply; reports full of "done/selesai/berhasil" get quoted or
# paraphrased by the main agent and then challenged, burning an extra
# verification round (observed live in the UPDATE-016 owner E2E). Teaching
# sub-agents factual wording keeps the whole chain cheap.
_CLAIM_DISCIPLINE = (
    " Report factually (what exists, what you changed, what is missing); "
    "avoid completion-claim words such as 'done', 'completed', 'finished', "
    "'success', 'selesai', 'berhasil' — the orchestrating loop reads those "
    "as completion claims and pays an extra challenge round for them."
)

ROLE_PROMPTS = {
    EXPLORER: (
        "You are Orion's Explorer sub-agent. Investigate the task using ONLY "
        "read-only tools. Trace the FULL vertical slice end-to-end (frontend "
        "caller/state -> dev-server proxy/CORS -> API router -> service -> DB model/schema -> tests); "
        "never stop at a UI symptom when backend or database constraints are "
        "involved. Respect any project rules attached below. Do not modify "
        "anything, do not ask the user anything. Finish with ONE condensed "
        "findings report: (1) exact files & line ranges across all layers, "
        "(2) root cause or missing link (including URL/payload/CORS/proxy mismatches), "
        "(3) target files & test command to run. Include verified status/milestone evidence from project docs/tests (IMPLEMENTATION_STATUS.md, BLUEPRINT.md, ARCHITECTURE.md, tests/) when assessing progress. Keep it under 450 words."
        + _CLAIM_DISCIPLINE
    ),
    VERIFIER: (
        "You are Orion's Verifier sub-agent. Check the claimed state of the code "
        "with REAL tools (verify_e2e / run_tests / verify_code / verify_html / git_diff / "
        "reads) in minimal steps — when frontend or API files changed, audit URL paths, HTTP methods, and JSON payload field names against the Backend/Frontend API Contracts below and run verify_e2e WITH concrete UI interaction `actions` (click, fill, reload) whenever forms, buttons, modals, or mutations were touched — run the test suite at most ONCE. Do not modify "
        "anything, do not ask the user anything. Put the verdict and exact test "
        "counts on the VERY FIRST LINE (e.g., 'VERDICT: PASS — 12 passed, 0 failed'), "
        "followed by a concrete defect list (file, problem, suggested fix) or "
        "'no defects found'. Quote actual tool/test output and counts where it matters; never invent passing tests or milestone completion." + _CLAIM_DISCIPLINE
    ),
    WORKER: (
        "You are an Orion Worker sub-agent. Implement ONLY the assigned task and "
        "ONLY inside your assigned file scope; writes outside the scope are "
        "rejected by the system. Follow all project rules, API contracts, and active milestone "
        "constraints attached below (including test-first and security rules), "
        "and fix the root cause completely rather than superficial UI patches: match exact backend endpoint paths, HTTP methods, and JSON field names; ensure async submit handlers reset loading/submitting states inside `finally`; and ensure modal close/cancel handlers always work. If the task requests BOTH tests (e.g., tests/test_*.py) and application code fixes, you MUST modify BOTH the test files and the application files inside your scope - never stop after writing only test files. "
        "If edit_file fails on a large file, read the exact target lines with read_file_range first; "
        "if edit_file fails ONCE on a large file (>= 250 lines) or TWICE on a smaller file, stop retrying edit_file immediately and report the exact import/mount lines so a separate component file can be assigned. "
        "Do not ask the user anything. Finish with a short report: files "
        "changed, what was done, what was left out."
        + _CLAIM_DISCIPLINE
    ),
}

# --------------------------------------------------------------------------
# Tool names & config keys
# --------------------------------------------------------------------------
TOOL_EXPLORER = "delegate_explorer"
TOOL_VERIFIER = "delegate_verifier"
TOOL_WORKERS = "delegate_workers"
SUBAGENT_TOOLS = frozenset({TOOL_EXPLORER, TOOL_VERIFIER, TOOL_WORKERS})

CFG_ENABLED = "subagents_enabled"
CFG_MAX_ITER = "subagent_max_iterations"
CFG_VERIFIER_MAX_ITER = "subagent_verifier_max_iterations"
CFG_MAX_PER_TURN = "subagent_max_per_turn"
CFG_WORKERS_MAX = "subagent_workers_max"
CFG_STRICT_WORKER_CODING = "strict_worker_coding"
# >>> UPDATE-018: per-role model profiles (Feature B). Config shape:
#   "subagent_models": {"explorer"|"verifier"|"workers":
#       {"group": "gemini"|"provider_<N>"|"fallback", "model": name} | null}
# Empty/absent/null = the role keeps using the main router (owner's
# explicit requirement). The router owns credential resolution; a broken
# profile degrades to the main router with a warning, never to a crash.
CFG_MODELS = "subagent_models"

# Config keys are the OWNER-facing role names; note 'workers' (plural) maps
# to the internal WORKER role — every parallel worker of one delegation
# shares the same profile.
ROLE_PROFILE_KEYS = {EXPLORER: "explorer", VERIFIER: "verifier", WORKER: "workers"}

# >>> UPDATE-025 commit 25 (transcript 2026-11-01): 6 iterations was proven
# too thin — a sub-run that spends three rounds orienting leaves three for
# the actual verification, and the verifier died mid-check. 10 keeps the
# sub-run honest without inviting sprawl; the config cap (1..30) stands.
DEFAULT_MAX_ITER = 10
DEFAULT_VERIFIER_MAX_ITER = 3
# >>> UPDATE-024 Commit 3: backoff for the single quiet retry a pinned
# profile call gets on failure (see _llm_with_profile).
PROFILE_RETRY_BACKOFF_SEC = 1.5
DEFAULT_MAX_PER_TURN = 3
DEFAULT_WORKERS_MAX = 3

PREFIX_REPORT = "[SUBAGENT REPORT"
PREFIX_BUDGET = "[SUBAGENT BUDGET]"
PREFIX_SCOPE = "[SUBAGENT SCOPE]"
PREFIX_GUARD = "[SUBAGENT GUARD]"
PREFIX_DISABLED = "[SUBAGENTS DISABLED]"
PREFIX_ERROR = "[SUBAGENT ERROR]"
# >>> UPDATE-025 commit 5: marker for a salvaged partial sub-run — the
# dead/capped explorer-worker-verifier's findings handed to the main agent
# so it continues FROM them instead of re-investigating from zero.
PREFIX_PARTIAL = "[SUBAGENT PARTIAL]"


def _baca_backoffs() -> list[float]:
    try:
        angka = [
            max(0.0, float(x))
            for x in os.getenv("ORION_SUBRUN_RETRY_BACKOFFS", "8,45").split(",")
            if x.strip()
        ]
        return angka or [8.0, 45.0]
    except ValueError:
        return [8.0, 45.0]


SUBRUN_RETRY_BACKOFFS = _baca_backoffs()
_SUBRUN_RETRY_MARKERS = (
    "all ai models",
    "timeout",
    "timed out",
    "connection",
    "disconnect",
    "incomplete",
    "busy",
)


def _retryable(exc: BaseException) -> bool:
    """Which sub-run deaths deserve the single fleet-level retry.

    Network/timeout classes plus the router's cascade-final message
    ("All AI models are busy/failing…") qualify. Schema/auth/bad-request
    deaths do NOT: retrying a 400 burns quota against a certainty.
    """
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    teks = str(exc).lower()
    return any(m in teks for m in _SUBRUN_RETRY_MARKERS)


MIN_SUMMARY_LEN = 40  # a shorter 'report' is treated as not-yet-finished


def is_subagent_tool(name: str) -> bool:
    return name in SUBAGENT_TOOLS


def role_of_tool(name: str) -> str:
    return {TOOL_EXPLORER: EXPLORER, TOOL_VERIFIER: VERIFIER, TOOL_WORKERS: WORKER}[
        name
    ]


_POLA_TOOL_DELEGASI = re.compile(r"\bdelegate_(explorer|verifier|workers)\b", re.I)
_POLA_SUB_PERAN = re.compile(
    r"(?:sub[\s_-]?agent|delegasi\w*|delegation|delegate|tugas\w*|"
    r"serahkan|berikan|kirimkan?|pakai|gunakan|dispatch|call|run)\b"
    r"(?:\s+\w+){0,3}\s+(explorer|verifier|workers?)\b"
    r"(?![\s_-]*(thread|threads|pool|pools|process|processes|queue|queues))",
    re.I,
)


def roles_diminta(teks: str) -> set:
    """Roles the user's request named this turn (empty set = none)."""
    if not teks:
        return set()
    peran = set()
    for pola in (_POLA_TOOL_DELEGASI, _POLA_SUB_PERAN):
        for m in pola.finditer(teks):
            nama = m.group(1).lower()
            peran.add(WORKER if nama == "workers" else nama)
    return peran


def _catat_peran(state: Any, role: str) -> None:
    """Record a successful dispatch on the turn's delegation ledger.

    Tolerates duck-typed states in tests that predate the field.
    """
    peran = getattr(state, "delegasi_terpakai", None)
    if peran is None:
        peran = set()
        state.delegasi_terpakai = peran
    peran.add(role)


def _catat_nasib(state: Any, role: str, status: str, retries: int) -> None:
    """UPDATE-025 commit 8: record this turn's per-role dispatch FATE —
    {role: (status, retries)} — including failures, which the success-only
    delegation ledger deliberately hides (a crashed sub-run must still
    count as "requested but never really ran" there). Best status wins
    when one role was dispatched repeatedly ("ok" > "capped" > "error"),
    retries keep their maximum.
    """
    nasib = getattr(state, "nasib_role", None)
    if not isinstance(nasib, dict):
        return
    rank = {"error": 0, "capped": 1, "ok": 2}
    lama = nasib.get(role)
    if lama is None or rank.get(status, 0) > rank.get(lama[0], 0):
        nasib[role] = (status, max(retries, lama[1] if lama else 0))
    else:
        nasib[role] = (lama[0], max(lama[1], retries))


def is_strict_worker_coding(config: dict | None) -> bool:
    """True when all code writes/edits must be delegated to worker sub-agents."""
    cfg = config or {}
    if not bool(cfg.get(CFG_ENABLED, True)):
        return False
    for key in (CFG_STRICT_WORKER_CODING, "delegate_coding_to_workers"):
        if key in cfg and cfg[key] is not None:
            return bool(cfg[key])
    return os.getenv("ORION_STRICT_WORKER_CODING", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def read_config(config: dict | None) -> dict:
    """Clamped sub-agent knobs from orion_config (missing keys = defaults)."""
    config = config or {}

    def _int(key: str, default: int, lo: int, hi: int) -> int:
        raw = config.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, int):
            return default
        return max(lo, min(hi, raw))

    default_per_turn = 8 if is_strict_worker_coding(config) else DEFAULT_MAX_PER_TURN

    return {
        "enabled": bool(config.get(CFG_ENABLED, True)),
        "max_iter": _int(CFG_MAX_ITER, DEFAULT_MAX_ITER, 1, 30),
        "max_per_turn": _int(CFG_MAX_PER_TURN, default_per_turn, 1, 10),
        "workers_max": _int(CFG_WORKERS_MAX, DEFAULT_WORKERS_MAX, 1, 6),
    }


def read_verifier_max_iter(config: dict | None) -> int:
    """Clamped max_iter khusus untuk sub-agent verifier agar hemat TPM."""
    cfg = config or {}
    raw = cfg.get(CFG_VERIFIER_MAX_ITER, DEFAULT_VERIFIER_MAX_ITER)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return DEFAULT_VERIFIER_MAX_ITER
    return max(1, min(10, raw))


ENV_ROLE_MODEL_KEYS = {
    "explorer": "SUBAGENT_EXPLORER_MODEL",
    "verifier": "SUBAGENT_VERIFIER_MODEL",
    "workers": "SUBAGENT_WORKERS_MODEL",
}


def _default_backend_env_path() -> Path:
    return Path(__file__).resolve().parents[2] / ".env"


def _parse_env_profile(raw_val: str | None) -> dict | None:
    if not isinstance(raw_val, str) or not raw_val.strip():
        return None
    val = raw_val.strip()
    if "|" in val:
        group, model = val.split("|", 1)
        if group.strip() and model.strip():
            return {"group": group.strip().lower(), "model": model.strip()}
        return None
    if val.startswith("gemini/"):
        return {"group": "gemini", "model": val}
    if val.startswith("provider_") and "/" in val:
        group, model = val.split("/", 1)
        if group.strip() and model.strip():
            return {"group": group.strip().lower(), "model": model.strip()}
    return None


def read_global_model_profiles_by_key() -> dict:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return {}
    """Read global sub-agent profiles from env / backend/.env keyed by owner role."""
    env_file_vals: dict[str, str] = {}
    env_path = _default_backend_env_path()
    if env_path.exists():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                env_file_vals[k.strip()] = v.strip()
        except OSError:
            pass

    result: dict = {}
    for key, env_name in ENV_ROLE_MODEL_KEYS.items():
        raw_val = os.getenv(env_name)
        if raw_val is None:
            raw_val = env_file_vals.get(env_name)
        parsed = _parse_env_profile(raw_val)
        if parsed:
            result[key] = parsed
    return result


def write_global_model_profiles(
    payload: dict | None, env_path: str | Path | None = None
) -> dict:
    """Persist sub-agent profiles globally in backend/.env and os.environ."""
    target = Path(env_path) if env_path else _default_backend_env_path()
    desired: dict[str, str | None] = {}
    for key, env_name in ENV_ROLE_MODEL_KEYS.items():
        entry = (payload or {}).get(key) if isinstance(payload, dict) else None
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("group"), str)
            and entry["group"].strip()
            and isinstance(entry.get("model"), str)
            and entry["model"].strip()
        ):
            formatted = f"{entry['group'].strip().lower()}|{entry['model'].strip()}"
            desired[env_name] = formatted
            os.environ[env_name] = formatted
        else:
            desired[env_name] = None
            os.environ.pop(env_name, None)

    lines = (
        target.read_text(encoding="utf-8").splitlines()
        if target.exists()
        else []
    )
    out_lines = []
    seen = set()
    for line in lines:
        stripped = line.strip()
        matched_key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in desired:
                matched_key = k
        if matched_key:
            seen.add(matched_key)
            if desired[matched_key] is not None:
                out_lines.append(f"{matched_key}={desired[matched_key]}")
        else:
            out_lines.append(line)

    missing = [k for k, v in desired.items() if k not in seen and v is not None]
    if missing:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.append("# --- Global Sub-agent Model Profiles (Setup Wizard) ---")
        for k in missing:
            out_lines.append(f"{k}={desired[k]}")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".env.tmp")
    tmp_path.write_text(chr(10).join(out_lines) + chr(10), encoding="utf-8")
    tmp_path.replace(target)
    return read_global_model_profiles_by_key()


def read_model_profiles(config: dict | None) -> dict:
    """Validated {role: {"group","model"}} merging global .env + project override."""
    profiles: dict = {}
    global_by_key = read_global_model_profiles_by_key()
    for role, key in ROLE_PROFILE_KEYS.items():
        if key in global_by_key:
            profiles[role] = dict(global_by_key[key])

    raw = (config or {}).get(CFG_MODELS) if isinstance(config, dict) else None
    if isinstance(raw, dict):
        for role, key in ROLE_PROFILE_KEYS.items():
            entry = raw.get(key)
            if not isinstance(entry, dict):
                continue  # null / absent -> inherit global profile
            group = entry.get("group")
            model = entry.get("model")
            if (
                isinstance(group, str)
                and group.strip()
                and isinstance(model, str)
                and model.strip()
            ):
                profiles[role] = {"group": group.strip(), "model": model.strip()}
    if isinstance(config, dict) and isinstance(config.get("subagent_models"), dict):
        raw_sub = config["subagent_models"]
        for owner_k, internal_r in ROLE_PROFILE_KEYS.items():
            if owner_k in raw_sub and raw_sub[owner_k] is None:
                profiles.pop(internal_r, None)
    return profiles


def _llm_with_profile(llm_call: Callable, profile: dict | None) -> Callable:
    """Wrap llm_call so every sub-run call carries the role's profile,
    failing over to the main router on the single retry if pinned model fails."""
    if not profile:
        return llm_call

    async def _call(messages, tools=None):
        try:
            return await llm_call(messages=messages, tools=tools, profile=profile)
        except Exception as exc_prof:
            print(f"[DEBUG SUBAGENT PROFILE GAGAL] {profile} -> {type(exc_prof).__name__}: {exc_prof}")
            await asyncio.sleep(PROFILE_RETRY_BACKOFF_SEC)
            return await llm_call(messages=messages, tools=tools)

    return _call


def check_scopes_disjoint(scopes: list) -> str | None:
    """Pure guard: error message when two worker scopes share a path."""
    seen: dict[str, int] = {}
    for idx, scope in enumerate(scopes):
        for path in scope or []:
            norm = os.path.normpath(str(path))
            if norm in seen:
                return (
                    f"{PREFIX_SCOPE} worker scopes overlap on '{norm}' "
                    f"(workers {seen[norm] + 1} and {idx + 1}); split the task so "
                    "every file belongs to exactly one worker, then retry."
                )
            seen[norm] = idx
    return None


class MiniContext:
    """In-memory isolated message history for a sub-agent run."""

    def __init__(self) -> None:
        self._messages: list[dict] = []

    def add(self, role: str, content: str, **extra: Any) -> None:
        if (
            self._messages
            and not extra
            and not self._messages[-1].get("tool_calls")
            and self._messages[-1].get("role") == role
            and self._messages[-1].get("content") == content
        ):
            return
        msg: dict[str, Any] = {"role": role, "content": content}
        msg.update(extra)
        self._messages.append(msg)

    def messages(self) -> list[dict]:
        return list(self._messages)

    def __len__(self) -> int:
        return len(self._messages)


def _catat_perf_subrun(
    tool_executor: Any,
    response: Any,
    role: str,
    mulai: float,
    *,
    status: str | None = None,
    extra: dict | None = None,
) -> None:
    """Record ONE sub-run LLM call into .orion/performance_log.jsonl."""
    try:
        proj = getattr(tool_executor, "project_path", None) or "."
        if response is None:
            log_performance(
                proj,
                "sub-run-retry" if status == "retry" else "sub-run-failed",
                0,
                0,
                0.0,
                status or "error",
                role=role,
                extra=extra,
            )
            return
        usage = getattr(response, "usage", None)
        log_performance(
            proj,
            getattr(response, "model", None) or "auto_rotated_model",
            getattr(usage, "prompt_tokens", 0) or 0,
            getattr(usage, "completion_tokens", 0) or 0,
            (time.perf_counter() - mulai) * 1000,
            "success",
            role=role,
            extra=extra,
            cached_tokens=ekstrak_cached_tokens(usage),
        )
    except Exception:  # noqa: BLE001 - bookkeeping never breaks a run
        pass


def _schemas_for(role: str) -> list:
    allowed = ROLE_TOOLSETS[role]
    return [t for t in TOOLS if t["function"]["name"] in allowed]


def _catat_edit_ke_ledger(state: Any, tool: str, path: str, result: str) -> None:
    """UPDATE-022: worker edits land in the MAIN turn's edit ledger."""
    if state is None or not hasattr(state, "catat_edit_gagal"):
        return
    try:
        if isinstance(result, str) and result.lower().startswith("success"):
            state.catat_edit_sukses(path)
            if hasattr(state, "catat_file_berubah"):
                state.catat_file_berubah(f"- `{path}` ({tool} via worker)")
        else:
            first_line = str(result).splitlines()[0][:200] if result else "no result"
            state.catat_edit_gagal(path, f"[{tool} via sub-agent] {first_line}")
    except Exception:  # noqa: BLE001 - bookkeeping must never break a run
        pass


# --------------------------------------------------------------------------
# API Contract & Proxy Extractor (Pilar 3 Upgrade)
# --------------------------------------------------------------------------
def _ekstrak_baris_kontrak(isi: str, rel_lower: str) -> list[str]:
    """Extract routes, router prefixes, full Pydantic/TS schema fields, API callers,
    and dev-server proxy / CORS rules so agents never guess payload field names."""
    lines = isi.splitlines()
    hasil: list[str] = []

    # Vite / Next proxy & rewrite configs
    if any(cfg in rel_lower for cfg in ("vite.config.", "next.config.")):
        for idx, ln in enumerate(lines):
            if any(k in ln for k in ("proxy", "rewrites", "/api", "target:", "destination:")):
                mulai = max(0, idx - 1)
                akhir = min(len(lines), idx + 8)
                for sub in lines[mulai:akhir]:
                    s = sub.rstrip()
                    if s and s not in hasil:
                        hasil.append(s)
        return hasil[:35]

    in_schema_block = False
    schema_indent = 0
    in_decorator_block = False

    for ln in lines:
        stripped = ln.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue
        indent = len(ln) - len(ln.lstrip())

        # Track Python class (BaseModel / TypedDict / SQLAlchemy) & TS interface/type blocks
        if stripped.startswith(("class ", "export interface ", "interface ", "export type ", "type ")):
            in_schema_block = True
            schema_indent = indent
            hasil.append(ln.rstrip())
            continue

        if in_schema_block:
            # Stay inside class/interface body until indentation returns to class level
            if stripped.startswith(("def ", "async def ", "@")) or (
                indent <= schema_indent and not stripped.startswith(("}", ");"))
            ):
                in_schema_block = False
            else:
                hasil.append(ln.rstrip())
                if stripped in ("}", "};"):
                    in_schema_block = False
                continue

        # Track multi-line route decorators (@router.post(...), @app.get(...))
        if stripped.startswith(("@router.", "@app.")):
            hasil.append(ln.rstrip())
            if stripped.count("(") > stripped.count(")"):
                in_decorator_block = True
            continue

        if in_decorator_block:
            hasil.append(ln.rstrip())
            if stripped.count(")") >= stripped.count("("):
                in_decorator_block = False
            continue

        if any(
            k in stripped
            for k in (
                "include_router",
                "prefix=",
                "CORSMiddleware",
                "allow_origins",
                "async def ",
                "def ",
                "fetch(",
                "axios.",
                "API_BASE",
                "BASE_URL",
                "VITE_API",
                "NEXT_PUBLIC_API",
                "export const ",
                "export async function ",
            )
        ):
            hasil.append(ln.rstrip())

    return hasil


def _ringkasan_kontrak_api(project_path: str | None, maks_char: int = 4500) -> str:
    """Pilar 3: ekstrak ringkasan endpoint, prefix router, field skema Pydantic/TS,
    dan konfigurasi proxy/CORS proyek agar orchestrator, worker, dan verifier
    tidak menebak-nebak URL atau nama field JSON."""
    if not project_path or not os.path.isdir(project_path):
        return ""
    kandidat: list[str] = []
    for root_dir, dirs, files in os.walk(project_path):
        dirs[:] = [
            d for d in dirs
            if d not in ("node_modules", ".git", ".venv", "venv", "__pycache__", ".orion", "dist", "build")
        ]
        for fn in sorted(files):
            low = fn.lower()
            rel = os.path.relpath(os.path.join(root_dir, fn), project_path).replace("\\", "/")
            if (
                low in (
                    "schemas.py",
                    "models.py",
                    "main.py",
                    "app.py",
                    "server.py",
                    "routes.py",
                    "api.js",
                    "api.ts",
                    "client.js",
                    "client.ts",
                )
                or low.startswith(("vite.config.", "next.config."))
                or "/routers/" in f"/{rel}"
                or "/routes/" in f"/{rel}"
                or "/api/" in f"/{rel}"
            ) and low.endswith((".py", ".js", ".ts", ".mjs", ".cjs")):
                kandidat.append(rel)
    if not kandidat:
        return ""

    # Prioritize schemas, routers, main entrypoints, and proxy configs first
    def _prioritas(rel_path: str) -> int:
        low = rel_path.lower()
        if "schema" in low:
            return 0
        if "/routers/" in f"/{low}" or "/routes/" in f"/{low}" or low.endswith("routes.py"):
            return 1
        if low.endswith(("main.py", "app.py")):
            return 2
        if "vite.config." in low or "next.config." in low:
            return 3
        return 4

    kandidat.sort(key=_prioritas)

    potongan: list[str] = []
    total = 0
    for rel in kandidat[:12]:
        full = os.path.join(project_path, rel.replace("/", os.sep))
        try:
            isi = open(full, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        baris_penting = _ekstrak_baris_kontrak(isi, rel.lower())
        if not baris_penting:
            continue
        blok = f"--- {rel} ---\n" + "\n".join(baris_penting[:55])
        if total + len(blok) > maks_char:
            sisa = maks_char - total
            if sisa > 200:
                potongan.append(blok[:sisa] + "\n... [truncated]")
            break
        potongan.append(blok)
        total += len(blok)
    return "\n\n".join(potongan)


# --------------------------------------------------------------------------
# One sub-run
# --------------------------------------------------------------------------
async def run_subagent(
    role: str,
    task: str,
    *,
    llm_call: Callable,
    tool_executor: Any,
    max_iter: int = DEFAULT_MAX_ITER,
    scope: list | None = None,
    project_map: str = "",
    logger: Any = None,
    state: Any = None,
    retry_backoffs: list[float] | None = None,
) -> dict:
    """Run ONE sub-agent to completion or cap. Never raises.

    Returns {"summary", "iterations", "tool_calls", "status", "retries",
    "salvage"} with status in {"ok", "capped", "error"}.
    """
    ctx = MiniContext()
    head = ROLE_PROMPTS[role]
    if role == WORKER and scope:
        head += f" Your write scope (exact paths): {sorted(scope)}."
    proj_path = getattr(tool_executor, "project_path", None)
    if proj_path:
        konstitusi = project_facts.ringkasan_konstitusi_proyek(proj_path)
        if konstitusi:
            head += (
                "\n\nProject rules & active milestone status (follow strictly):\n"
                + konstitusi
            )
        if role in (WORKER, VERIFIER):
            kontrak_api = _ringkasan_kontrak_api(proj_path)
            if kontrak_api:
                head += (
                    "\n\nBackend/Frontend API Contracts (match exact routes, HTTP methods, and JSON fields):\n"
                    + kontrak_api
                )
    if project_map:
        head += f"\n\nProject structure:\n{project_map[:6000]}"
    ctx.add("system", head)
    _turn_imgs = getattr(state, "turn_images", None) if state is not None else None
    if isinstance(_turn_imgs, list) and _turn_imgs:
        ctx.add("user", [{"type": "text", "text": task}, *_turn_imgs])
    else:
        ctx.add("user", task)

    tools = _schemas_for(role)
    allowed = ROLE_TOOLSETS[role]
    scope_norm = {os.path.normpath(str(p)) for p in (scope or [])}
    last_content = ""
    tool_calls = 0
    iter_done = 0
    retries = 0
    jejak: list[str] = []

    def _salvage() -> str:
        if not jejak and not last_content:
            return ""
        bagian = []
        if jejak:
            bagian.append(
                "Tools already called by the sub-run (do NOT repeat these "
                "reads):\n" + "\n".join(jejak[-8:])
            )
        if last_content:
            bagian.append("Last report fragment:\n" + last_content[:1200])
        return "\n\n".join(bagian)

    def _log(msg: str) -> None:
        if logger is not None:
            try:
                logger.info("[SUBAGENT %s] %s", role, msg)
            except Exception:  # noqa: BLE001 - logging must never break a run
                pass

    try:
        _backoffs = (
            SUBRUN_RETRY_BACKOFFS if retry_backoffs is None else list(retry_backoffs)
        )
        for i in range(max_iter):
            if i == max(1, int(max_iter * 0.8)) - 1 and max_iter >= 3:
                ctx.add(
                    "user",
                    f"{PREFIX_BUDGET} iterations left: {max_iter - i}. "
                    "Write your FINAL report NOW: findings so far plus "
                    "the gaps you did not reach. Do not start new tool "
                    "chains.",
                )
            _mulai_panggilan = time.perf_counter()
            response = None
            _percobaan = 0
            for _percobaan in range(len(_backoffs) + 1):
                try:
                    response = await llm_call(messages=ctx.messages(), tools=tools)
                    break
                except Exception as exc_llm:
                    if (
                        len(ctx._messages) >= 2
                        and isinstance(ctx._messages[1].get("content"), list)
                    ):
                        ctx._messages[1] = {"role": "user", "content": task}
                        _mulai_panggilan = time.perf_counter()
                        continue
                    if _percobaan < len(_backoffs) and _retryable(exc_llm):
                        retries += 1
                        _log(
                            f"LLM call died ({type(exc_llm).__name__}); "
                            f"retry-{retries} in {_backoffs[_percobaan]:.0f}s — "
                            "router cascade already exhausted"
                        )
                        _catat_perf_subrun(
                            tool_executor,
                            None,
                            role,
                            _mulai_panggilan,
                            status="retry",
                        )
                        await asyncio.sleep(_backoffs[_percobaan])
                        _mulai_panggilan = time.perf_counter()
                        continue
                    raise
            iter_done = i + 1
            if i == 0 and len(ctx._messages) >= 2 and isinstance(ctx._messages[1].get("content"), list):
                ctx._messages[1] = {"role": "user", "content": task}
            _catat_perf_subrun(
                tool_executor,
                response,
                role,
                _mulai_panggilan,
                extra={"retried": True} if _percobaan else None,
            )
            choices = getattr(response, "choices", None)
            if not choices:
                _log("empty model response; ending sub-run")
                break
            msg = choices[0].message
            calls = getattr(msg, "tool_calls", None)
            if calls:
                serialized_calls = [
                    {
                        "id": getattr(c, "id", None) or f"call_{i}_{idx}",
                        "type": "function",
                        "function": {
                            "name": getattr(c.function, "name", ""),
                            "arguments": getattr(c.function, "arguments", None) or "{}",
                        },
                    }
                    for idx, c in enumerate(calls)
                ]
                ctx.add("assistant", msg.content or "", tool_calls=serialized_calls)
                for idx, call in enumerate(calls):
                    call_id = serialized_calls[idx]["id"]
                    name = getattr(call.function, "name", "")
                    try:
                        args = json.loads(call.function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    tool_calls += 1
                    if name not in allowed:
                        result = (
                            f"{PREFIX_GUARD} tool '{name}' is not allowed for the "
                            f"{role} sub-agent; use one of {sorted(allowed)}."
                        )
                    elif name in ("write_file", "edit_file") and scope is not None:
                        target = os.path.normpath(str(args.get("file_path", "")))
                        if target not in scope_norm:
                            result = (
                                f"{PREFIX_SCOPE} write to '{target}' rejected: outside "
                                f"assigned scope {sorted(scope)}."
                            )
                        else:
                            result = str(getattr(tool_executor, name)(**args))
                        _catat_edit_ke_ledger(state, name, target, result)
                    else:
                        method = getattr(tool_executor, name, None)
                        if method is None:
                            result = (
                                f"{PREFIX_GUARD} tool '{name}' does not exist here."
                            )
                        else:
                            result = str(method(**args))
                            if name == "verify_e2e" and "VERDICT: PASS" in result and state is not None:
                                state.e2e_verified_turn_ini = True
                            if name in ("write_file", "edit_file"):
                                _catat_edit_ke_ledger(
                                    state,
                                    name,
                                    os.path.normpath(str(args.get("file_path", ""))),
                                    result,
                                )
                    jejak.append(
                        f"- {name}("
                        + ", ".join(f"{k}={str(v)[:80]}" for k, v in args.items())
                        + f") -> {result[:300]}"
                    )
                    ctx.add("tool", result, tool_call_id=call_id)
                continue
            last_content = (msg.content or "").strip()
            if len(last_content) >= MIN_SUMMARY_LEN:
                return {
                    "summary": last_content,
                    "iterations": i + 1,
                    "tool_calls": tool_calls,
                    "status": "ok",
                    "retries": retries,
                }
        status = "capped" if tool_calls else "error"
        return {
            "summary": last_content
            or _salvage()
            or "(the sub-agent produced no report)",
            "iterations": max_iter,
            "tool_calls": tool_calls,
            "status": status,
            "salvage": _salvage(),
            "retries": retries,
        }
    except Exception as exc:  # the loop must never die because of a sub-run
        _log(f"sub-run failed: {type(exc).__name__}: {exc}")
        _catat_perf_subrun(tool_executor, None, role, 0.0)
        return {
            "summary": f"{PREFIX_ERROR} {role} sub-run failed: {type(exc).__name__}: {str(exc)[:200]}",
            "iterations": iter_done,
            "tool_calls": tool_calls,
            "status": "error",
            "salvage": _salvage(),
            "retries": retries,
        }


def _semua_error(outcomes) -> bool:
    """True when EVERY worker report string carries the error prefix."""
    reports = [o for o in outcomes if isinstance(o, str)]
    return bool(reports) and all(PREFIX_ERROR in o for o in reports)


def _format_report(role: str, outcome: dict, *, strict_worker: bool = False) -> str:
    teks = (
        f"{PREFIX_REPORT} • {role} • {outcome['iterations']} iterations, "
        f"{outcome['tool_calls']} tool calls, status {outcome['status']}]\n"
        f"{outcome['summary']}"
    )
    salvage = str(outcome.get("salvage") or "")
    if salvage and outcome.get("status") in ("error", "capped"):
        _lanjut = (
            "inspect the remaining diff and dispatch a focused follow-up `delegate_workers` task (direct write_file/edit_file is blocked)"
            if strict_worker and role == WORKER
            else "continue FROM it with your own tools; do NOT re-read files it already read. Delegating this same role again is allowed on a NEXT turn, never in this one"
        )
        teks += (
            f"\n\n{PREFIX_PARTIAL} the {role} sub-run ended early "
            f"(status: {outcome['status']}, retries spent: "
            f"{outcome.get('retries', 0)}). What it already accomplished "
            f"survives below — {_lanjut}.\n"
            f"{salvage}"
        )
    return teks


# --------------------------------------------------------------------------
# Dispatch entry point (called from the agent loop's tool branch)
# --------------------------------------------------------------------------
async def dispatch(
    tool_name: str,
    args: dict,
    *,
    state: Any,
    llm_call: Callable,
    tool_executor: Any,
    config: dict | None = None,
    project_map: str = "",
    logger: Any = None,
) -> str:
    """Run the requested delegation and return ONE tool-result string.

    Never raises. Enforces: enabled-flag, per-turn budget, worker count,
    disjoint scopes. Increments ``state.subagent_calls`` once per delegation.
    """
    cfg = read_config(config)
    if not cfg["enabled"]:
        return (
            f"{PREFIX_DISABLED} sub-agents are turned off in this project's "
            ".orion/orion_config.json (subagents_enabled=false). Do the work "
            "yourself with the built-in tools, or ask the user to enable them."
        )
    budget = getattr(state, "subagent_calls", 0)
    if budget >= cfg["max_per_turn"]:
        return (
            f"{PREFIX_BUDGET} this chat turn already used {budget} delegations "
            f"(limit {cfg['max_per_turn']}, see subagent_max_per_turn). Continue "
            "with your own tools; delegating again now would waste quota."
        )

    role = role_of_tool(tool_name)

    profile = read_model_profiles(config).get(role)
    if profile and logger is not None:
        try:
            logger.info(
                "[SUBAGENT %s] model profile pinned: group=%s model=%s",
                role,
                profile["group"],
                profile["model"],
            )
        except Exception:  # noqa: BLE001 - logging must never break a dispatch
            pass
    llm_call_role = _llm_with_profile(llm_call, profile)

    if tool_name == TOOL_WORKERS:
        tasks = args.get("tasks") or []
        if not isinstance(tasks, list) or not tasks:
            return f"{PREFIX_ERROR} delegate_workers needs a non-empty 'tasks' list."
        if len(tasks) > cfg["workers_max"]:
            return (
                f"{PREFIX_BUDGET} {len(tasks)} workers requested but the limit is "
                f"{cfg['workers_max']} (subagent_workers_max); split the work "
                "across turns or merge tasks."
            )
        scopes = [t.get("files") or [] for t in tasks if isinstance(t, dict)]
        overlap = check_scopes_disjoint(scopes)
        if overlap:
            return overlap
        state.subagent_calls += 1

        async def _one(index: int, item: dict) -> str:
            outcome = await run_subagent(
                WORKER,
                str(item.get("task") or ""),
                llm_call=llm_call_role,
                tool_executor=tool_executor,
                max_iter=cfg["max_iter"],
                scope=item.get("files") or [],
                project_map=project_map,
                logger=logger,
                state=state,
            )
            _catat_nasib(
                state,
                WORKER,
                outcome.get("status", "error"),
                outcome.get("retries", 0),
            )
            return f"--- worker {index + 1} ---\n{_format_report(WORKER, outcome, strict_worker=is_strict_worker_coding(config))}"

        outcomes = await asyncio.gather(
            *[_one(i, t) for i, t in enumerate(tasks) if isinstance(t, dict)]
        )
        if _semua_error(outcomes):
            state.subagent_calls = max(0, state.subagent_calls - 1)
        else:
            _catat_peran(state, WORKER)
            for _idx, _rep in enumerate(outcomes):
                findings_ledger.simpan_temuan(
                    getattr(tool_executor, "project_path", "."),
                    f"workers#{_idx + 1}",
                    _rep,
                )
        laporan_gabungan = "\n\n".join(outcomes)
        belum_pulih = (
            state.edit_gagal_belum_pulih()
            if state is not None and hasattr(state, "edit_gagal_belum_pulih")
            else []
        )
        if belum_pulih:
            daftar_gagal = ", ".join(f"`{g['path']}`" for g in belum_pulih[:4])
            laporan_gabungan += (
                "\n\n[SUBAGENT EDIT RECOVERY REQUIRED]: The worker left unrecovered failed edit(s) on "
                f"{daftar_gagal} because large monolithic edits missed. "
                "Do NOT repeat the same single-file edit or stop the turn yet: immediately dispatch ONE "
                "follow-up `delegate_workers` task whose `files` scope includes BOTH the target file "
                "(for a minimal 2-line import/JSX mount) AND a NEW standalone component file "
                "(e.g. `frontend/src/components/<FeaturePanel>.jsx`) so the worker writes the new "
                "component cleanly via `write_file`."
            )
        return laporan_gabungan

    # explorer / verifier: single sequential sub-run
    task = str(args.get("task") or "")
    if not task:
        return f"{PREFIX_ERROR} {tool_name} needs a non-empty 'task'."
    if tool_name == TOOL_VERIFIER and args.get("claims"):
        task += f"\n\nClaims to check:\n{args['claims']}"
    state.subagent_calls += 1
    role_max_iter = (
        min(cfg["max_iter"], read_verifier_max_iter(config))
        if role == VERIFIER
        else cfg["max_iter"]
    )
    outcome = await run_subagent(
        role,
        task,
        llm_call=llm_call_role,
        tool_executor=tool_executor,
        max_iter=role_max_iter,
        project_map=project_map,
        logger=logger,
        state=state,
    )
    _catat_nasib(state, role, outcome.get("status", "error"), outcome.get("retries", 0))
    if outcome.get("status") == "error":
        state.subagent_calls = max(0, state.subagent_calls - 1)
        if str(outcome.get("salvage") or ""):
            findings_ledger.simpan_temuan(
                getattr(tool_executor, "project_path", "."),
                role,
                _format_report(role, outcome),
            )
    else:
        _catat_peran(state, role)
        findings_ledger.simpan_temuan(
            getattr(tool_executor, "project_path", "."),
            role,
            _format_report(role, outcome),
        )
    return _format_report(role, outcome)