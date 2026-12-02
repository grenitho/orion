from app.services.project_facts import ringkasan_konstitusi_proyek
from app.services.subagent_manager import ROLE_PROMPTS, WORKER

def test_konstitusi_memindai_root_dan_docs_dengan_prioritas(tmp_path):
    (tmp_path / 'docs').mkdir()
    (tmp_path / 'README.md').write_text('# Demo App\nFastAPI + React', encoding='utf-8')
    (tmp_path / 'AGENTS.md').write_text('# Agents\nGunakan pytest.', encoding='utf-8')
    (tmp_path / 'docs' / 'SECURITY.md').write_text('# Security\nJangan simpan secret di repo.', encoding='utf-8')
    (tmp_path / 'docs' / 'IMPLEMENTATION_STATUS.md').write_text('# Status\nMilestone M1 aktif.', encoding='utf-8')
    (tmp_path / 'docs' / 'ARCHITECTURE.md').write_text('# Arch\nRouter -> Service -> DB.', encoding='utf-8')
    (tmp_path / 'docs' / 'BLUEPRINT.md').write_text('# Blueprint\nBIZ-1 wajib ada.', encoding='utf-8')
    (tmp_path / 'docs' / 'DESIGNSYSTEM.md').write_text('# Design\nGunakan token CSS.', encoding='utf-8')
    hasil = ringkasan_konstitusi_proyek(str(tmp_path))
    assert 'Protokol Dokumen Proyek' in hasil
    assert '### docs/SECURITY.md' in hasil
    assert '### AGENTS.md' in hasil
    assert '### docs/IMPLEMENTATION_STATUS.md' in hasil
    assert '### docs/ARCHITECTURE.md' in hasil
    assert '### docs/BLUEPRINT.md' in hasil
    assert '### docs/DESIGNSYSTEM.md' in hasil
    assert '### README.md' in hasil
    assert hasil.index('### docs/SECURITY.md') < hasil.index('### AGENTS.md') < hasil.index('### docs/IMPLEMENTATION_STATUS.md')

def test_kompatibilitas_mundur_dokumen_di_root(tmp_path):
    (tmp_path / 'SECURITY.md').write_text('Root security rule.', encoding='utf-8')
    (tmp_path / 'BLUEPRINT.md').write_text('Root blueprint rule.', encoding='utf-8')
    hasil = ringkasan_konstitusi_proyek(str(tmp_path))
    assert '### SECURITY.md' in hasil
    assert '### BLUEPRINT.md' in hasil

def test_ekstrak_larangan_keras_di_bagian_bawah_agents(tmp_path):
    filler = '\n'.join(f'- Konvensi umum nomor {i}: tulis kode bersih.' for i in range(140))
    agents_md = f'# Aturan Kerja\n{filler}\n\n## Larangan Keras (Hard Rules)\n- DILARANG keras memakai localStorage untuk token.\n'
    (tmp_path / 'AGENTS.md').write_text(agents_md, encoding='utf-8')
    hasil = ringkasan_konstitusi_proyek(str(tmp_path), max_chars=1600)
    assert '[Larangan Keras / Hard Rules]' in hasil
    assert 'DILARANG keras memakai localStorage' in hasil

def test_prompt_worker_wajib_ubah_kode_dan_tes():
    prompt = ROLE_PROMPTS[WORKER].lower()
    assert 'modify both' in prompt
    assert 'never stop after writing only test files' in prompt
