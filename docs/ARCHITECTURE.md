# Architecture — Project Orion

Dokumen ini mendefinisikan batas modul, alur runtime, kontrak HTTP/SSE, dan keputusan arsitektur utama **Project Orion** sebagai acuan sebelum melakukan *refactoring*, menambah *endpoint*, atau membangun **Standalone UI**.

---

## 1. Gambaran Sistem & Prinsip Arsitektur

Orion berjalan secara *local-first* pada `127.0.0.1` dengan pemisahan ketat antara **Control/Agent Plane (FastAPI Backend)** dan **Presentation Plane (VS Code Extension & Standalone UI)**:

```text
+-------------------------------------------------------------------+
|  Client Layer (VS Code Extension / Standalone UI)                 |
|  - Mengirim X-Orion-Token di header setiap request (kecuali /)    |
|  - Mengirim project_path & session_id secara eksplisit            |
|  - Mengonsumsi stream SSE 7-event beku dari POST /chat            |
+---------------------------------+---------------------------------+
                                  | HTTP + SSE (127.0.0.1:8000)
                                  v
+-------------------------------------------------------------------+
|  FastAPI Gateway & Middleware (`backend/app/main.py`)             |
|  - Bootstrap stdout rotation & dotenv sebelum import modul lain   |
|  - CORS (^vscode-webview:// + origin lokal) & shared_secret_guard |
|  - Lifespan: PID lock (`runtime_id`), auto_restore, MCP cleanup   |
|  - Registry Multi-Window (`ProjectContext`) & Multi-Session       |
+---+--------------------+--------------------+--------------------+
    |                    |                    |                    |
    v                    v                    v                    v
routers/projects.py  routers/models.py  routers/sessions.py  routers/chat.py
(/, /health,         (/models/options,  (/config,            (/chat,
 /set-project,        /models/config,    /clear-chat)         /execute-terminal,
 /runtime/forensics,  /models/test)                           /performance)
 /mcp/*)
    |                    |                    |                    |
    +--------------------+--------------------+--------------------+
                                  |
                                  v
+-------------------------------------------------------------------+
|  Core Agent & Services (`backend/app/services/`)                  |
|  - `agent_loop.py` (`aliran_agent`), `agent_disclosures.py`       |
|  - `llm_router.py` (Multi-key Gemini, OpenAI-compat, CF Workers)  |
|  - `tool_executor.py` & `tool_dispatch.py` (22 active tools)      |
|  - `subagent_manager.py` (explorer, verifier, workers)            |
|  - `context_manager.py`, `session_state.py`, `todo_manager.py`    |
|  - `mcp_manager.py`, `semantic_search.py`, `dependency_scanner.py`|
|  - `sse.py` & `stream_utils.py` (Kontrak frame SSE tunggal)       |
+-------------------------------------------------------------------+
```

### Keputusan Teknis Final (Jangan Diubah)
1. **Non-Streaming LLM + Custom SSE Loop (`stream=False`):** Backend memanggil LLM per iterasi dengan `stream=False` lalu memancarkan event SSE terstruktur sendiri agar setiap langkah agent dapat disisipi indikator status, pembaruan daftar tugas (`todo_update`), dan gerbang persetujuan terminal (`confirm_terminal`).
2. **Kontrak 7 Event SSE Beku (`backend/app/services/sse.py`):** Seluruh frame SSE wajib dirakit melalui `sse.ev(...)` menggunakan tepat 7 nama event beku: `status`, `token`, `ask_user`, `confirm_terminal`, `todo_update`, `error`, dan `done`. Dijaga oleh tes AST `backend/tests/test_sse.py`.
3. **Isolasi Multi-Window & Multi-Session (`ProjectContext` & `SessionContext`):** State proyek dan sesi disimpan per `(realpath(project_path), session_id)` di `main.py` dengan TTL & LRU eviction, serta sinkronisasi mundur ke global legacy (`_sync_legacy_globals`) untuk kompatibilitas tes lama.

---

## 2. Peta Modul Backend (`backend/app/`)

| Modul | Tanggung Jawab Utama |
| :--- | :--- |
| `main.py` (~800 baris) | Inisialisasi `FastAPI`, rotasi log stdout, `load_dotenv()`, `lifespan` (PID file + `auto_restore_project` + shutdown MCP), middleware `shared_secret_guard`, registry `ProjectContext`/`SessionContext`, `periksa_konsistensi_tools()`, dan registrasi 4 router. |
| `routers/projects.py` | Lifecycle proyek & diagnostik: `GET /`, `GET /health`, `GET /runtime/forensics`, `GET /mcp/status`, `POST /mcp/config`, `POST /set-project`, serta `_trigger_semantic_auto_index`. |
| `routers/models.py` | Manajemen profil LLM & sub-agent: `GET /models/options`, `POST /models/config`, `POST /models/test`, validasi profil `gemini`, `provider_1..99`, `fallback`, dan peran sub-agent (`explorer`, `verifier`, `workers`). |
| `routers/sessions.py` | Konfigurasi per-proyek & pembersihan sesi: `GET /config`, `POST /config`, `POST /clear-chat`, serta validasi parameter `.orion/orion_config.json`. |
| `routers/chat.py` | Eksekusi agent & telemetri: `POST /chat` (SSE stream + lampiran + inbox ingestion + editor diagnostics), `POST /execute-terminal` (eksekusi perintah yang telah disetujui), dan `GET /performance`. |
| `services/agent_loop.py` | Mesin loop agentik (`aliran_agent`), injeksi `blok_jangkar_tugas`, penegakan kelanjutan multi-todo, verifikasi klaim per-file, dan auto-correction error terminal. |
| `services/llm_router.py` | Antrean profil LLM multi-tier dengan rotasi API key, exponential backoff, jitter, dan dukungan `reasoning_effort`. |
| `services/tool_executor.py` & `tool_dispatch.py` | Implementasi dan dispatch 22 tool aktif (file I/O, `SEARCH`/`REPLACE` edit, pencarian regex & semantik, terminal dengan kill process-tree, git, backup, `verify_code`, `run_tests`, web search/fetch). |
| `services/project_facts.py` | Pemindai dokumen konstitusi proyek (`ringkasan_konstitusi_proyek`) dari root dan folder `docs/`. |

---

## 3. Kontrak API & Autentikasi untuk Client (Extension & Standalone UI)

* **Base URL:** `http://127.0.0.1:8000`
* **Autentikasi:** Semua endpoint selain `OPTIONS` dan `GET /` wajib menyertakan header `X-Orion-Token` yang nilainya dibaca dari file token lokal (`auth.token_file_path()`).
* **Konteks Multi-Sesi:** Client eksplisit (seperti Standalone UI atau multi-window VS Code) wajib mengirimkan `project_path` dan `session_id` pada payload `POST /chat`, `POST /execute-terminal`, `POST /clear-chat`, serta query parameter pada `GET /health`, `GET /config`, `GET /mcp/status`, dan `GET /performance`.
* **Protokol SSE (`POST /chat`):** Mengembalikan `text/event-stream` dengan format `data: {"type": "<event>", ...}

` dan selalu ditutup oleh tepat satu event `done` melalui `stream_utils.jamin_done(...)`.
