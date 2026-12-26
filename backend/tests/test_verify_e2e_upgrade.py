from __future__ import annotations

from app.services import agent_disclosures as ad
from app.services import subagent_manager as sm
from app.services import tool_dispatch as td
from app.services import tools_schema as ts
from app.services.session_state import SessionState
from app.services.tool_executor import ToolExecutor


def test_verify_e2e_registered_in_schema_dispatch_and_verifier():
    schemas = next(
        v for v in vars(ts).values()
        if isinstance(v, list) and v and isinstance(v[0], dict) and "function" in v[0]
    )
    names = {t["function"]["name"] for t in schemas}
    assert "verify_e2e" in names
    assert td.tool_sederhana("verify_e2e") is True
    assert "verify_e2e" in sm.VERIFY_TOOLS


def test_pilar3_ekstraksi_kontrak_api_otomatis(tmp_path):
    (tmp_path / "backend" / "app" / "routers").mkdir(parents=True)
    (tmp_path / "backend" / "app" / "schemas.py").write_text(
        "class CashAccountCreate(BaseModel):\n    name: str\n    opening_balance: float\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "app" / "routers" / "cash.py").write_text(
        '@router.post("/api/v1/cash-accounts")\ndef create_cash_account():\n    pass\n',
        encoding="utf-8",
    )
    ringkasan = sm._ringkasan_kontrak_api(str(tmp_path))
    assert "CashAccountCreate" in ringkasan
    assert "/api/v1/cash-accounts" in ringkasan


def test_pilar2_gerbang_e2e_hanya_aktif_pada_sesi_chat_dengan_perubahan_ui():
    st = SessionState()
    st.files_changed_this_turn.append("- `frontend/src/App.jsx` (edit_file)")
    assert ad._perlu_nudge_e2e(st) is False

    st.ada_chat_sesi = True
    assert ad._perlu_nudge_e2e(st) is True

    st.e2e_verified_turn_ini = True
    assert ad._perlu_nudge_e2e(st) is False


def test_pilar1_deteksi_perintah_server_otomatis(tmp_path):
    (tmp_path / "backend" / "app").mkdir(parents=True)
    (tmp_path / "backend" / "app" / "main.py").write_text("app = None\n", encoding="utf-8")
    (tmp_path / "frontend").mkdir(parents=True)
    (tmp_path / "frontend" / "package.json").write_text(
        '{"scripts": {"dev": "vite"}}', encoding="utf-8"
    )
    te = ToolExecutor(project_path=str(tmp_path))
    be_cmd, fe_cmd = te._deteksi_perintah_server()
    assert "uvicorn app.main:app" in be_cmd
    assert fe_cmd == "npm run dev"
