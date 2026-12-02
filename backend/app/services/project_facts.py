"""
project_facts.py — deterministic project-level facts (UPDATE-025 commit 9)
===========================================================================
Owner directive (2026-10-29): "Orion harus bisa proaktif, dan memberikan
saran. Dia tidak boleh seperti kuda yang ditutup matanya." The first
proactive fact worth a tooth is the cheapest one to detect deterministically:
WHETHER THE PROJECT HAS ANY PERSISTENCE LAYER AT ALL.

InvoiceFlow history: add-customer failures kept being investigated as
code defects (payload shapes, proxies, ports) while the structural
candidate — an in-memory store with no database behind it — was never
named to the owner, because nobody asked "is there a database?" and the
model only answers what it was asked. A bounded filesystem scan answers
that without semantics:

  * any *.db / *.sqlite / *.sqlite3 file (depth <= 3),
  * an ORM/driver in requirements.txt / pyproject.toml / setup.py
    (sqlalchemy, peewee, tortoise, psycopg, pymongo, redis, sqlite...),
  * a database/models module (database.py, models.py, db.py, schema
    dirs) at depth <= 3.

Node modules, venvs and .git are never walked. The scan runs ONLY when
an open failure thread is about stored/added data — never on ordinary
turns — so the cost is a few hundred stat calls on the rare relevant
turn, and the wolf cannot cry: absence of markers is a FACT, not a
guess, and the block states exactly what was checked.
"""

from __future__ import annotations

import os
import re

_SKIPS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", "dist", "build", ".next", ".orion",
}
_DB_EXT = (".db", ".sqlite", ".sqlite3")
_MODUL_DB = {"database.py", "models.py", "db.py", "dal.py", "persistence.py"}
_POLA_DEP = re.compile(
    r"sqlalchemy|databases\b|tortoise|peewee|psycopg|pymongo|motor\b|redis"
    r"|sqlite|prisma|sequelize|typeorm|knex|mongoose|django\b",
    re.I,
)
_DEP_FILES = ("requirements.txt", "pyproject.toml", "setup.py", "package.json")
_MAX_DEPTH = 3


def ada_persistensi(project_path: str) -> bool:
    """Bounded scan: does this project show ANY persistence marker?"""
    akar = os.path.abspath(project_path or ".")
    if not os.path.isdir(akar):
        return True  # cannot see the project => never claim the absence
    for dirpath, dirnames, filenames in os.walk(akar):
        kedalaman = os.path.relpath(dirpath, akar).count(os.sep)
        if kedalaman >= _MAX_DEPTH:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in _SKIPS]
        for fn in filenames:
            if fn.endswith(_DB_EXT) or fn.lower() in _MODUL_DB:
                return True
            if fn in _DEP_FILES:
                try:
                    with open(os.path.join(dirpath, fn), encoding="utf-8",
                              errors="ignore") as fh:
                        kepala = fh.read(200_000)
                    if _POLA_DEP.search(kepala):
                        return True
                except OSError:
                    continue
    return False


def blok_persistensi(project_path: str, bahasa: str = "en") -> str:
    """The fixed advisory block: fact + what was checked + the owner's
    options. Deterministic content — the model weaves it, never invents
    it, and cannot forget it. UPDATE-025 commit 13: rendered in the
    detected turn language so the system voice matches the user's."""
    if bahasa == "id":
        return (
            "\n\n**📦 Fakta terdeteksi — proyek ini TIDAK punya lapisan "
            "persistensi.** Sudah diperiksa dan tidak ada: file "
            "`*.db`/`*.sqlite*` apa pun, ORM/driver "
            "(sqlalchemy/peewee/psycopg/pymongo/redis/…) di requirements "
            "atau pyproject, dan modul gaya `database.py`/`models.py`. "
            "Data yang ditambah lewat aplikasi karenanya hidup HANYA di "
            "memori proses: lenyap setiap backend restart dan tidak "
            "pernah bertahan antar-sesi. Bila alur yang gagal "
            "mengharapkan catatan tambahan tetap ada, celah struktural "
            "inilah — bukan typo di kode — kandidat penyebab pertama.\n"
            "Opsi Anda, dari yang terkecil:\n"
            "1. **SQLite + SQLAlchemy** — satu file, aman untuk trial, query sungguhan;\n"
            "2. **JSON-file store** — penyimpanan permanen paling sederhana untuk satu user;\n"
            "3. **Tetap in-memory** — sah untuk trial sekali pakai, tetapi "
            "kehilangan data saat restart adalah PERILAKU YANG DIHARAPKAN, bukan bug.\n"
            "Katakan mana yang Anda pilih dan pipeline akan "
            "mengimplementasikan serta memverifikasinya. (Blok ini menyala "
            "sekali per utas kegagalan terbuka; pemindaiannya deterministik "
            "— tidak pernah menebak.)"
        )
    return (
        "\n\n**📦 Detected fact — this project has NO persistence layer.** "
        "Checked and absent: any `*.db`/`*.sqlite*` file, any ORM/driver "
        "(sqlalchemy/peewee/psycopg/pymongo/redis/…) in requirements or "
        "pyproject, and any `database.py`/`models.py`-style module. Data "
        "added through the app therefore lives ONLY in process memory: it "
        "vanishes on every backend restart and can never survive between "
        "sessions. If your failing flow expects added records to stick "
        "around, that structural gap — not a typo in the code — is the "
        "first candidate cause.\n"
        "Your options, smallest first:\n"
        "1. **SQLite + SQLAlchemy** — one file, trial-safe, real queries;\n"
        "2. **JSON-file store** — simplest durable store for single user;\n"
        "3. **Keep in-memory** — legitimate for a throwaway trial, but "
        "then data loss on restart is EXPECTED behaviour, not a bug.\n"
        "Say which one you want and the pipeline will implement and "
        "verify it. (This block fires once per open failure thread; the "
        "scan is deterministic — it never guesses.)"
    )


_DOKUMEN_KONSTITUSI_UTAMA = ('AGENTS.md', 'CLAUDE.md', 'IMPLEMENTATION_STATUS.md')
_DOKUMEN_KONSTITUSI_CADANGAN = ('SECURITY.md', 'ARCHITECTURE.md', 'Blueprint.md', 'BLUEPRINT.md', 'DESIGNSYSTEM.md', 'README.md')
_SPESIFIKASI_KONSTITUSI = (
    ('SECURITY.md', ('docs/SECURITY.md', 'SECURITY.md'), 0.22),
    ('AGENTS.md', ('AGENTS.md', 'CLAUDE.md', 'docs/AGENTS.md', 'docs/CLAUDE.md'), 0.34),
    ('IMPLEMENTATION_STATUS.md', ('docs/IMPLEMENTATION_STATUS.md', 'IMPLEMENTATION_STATUS.md'), 0.20),
    ('ARCHITECTURE.md', ('docs/ARCHITECTURE.md', 'ARCHITECTURE.md'), 0.14),
    ('BLUEPRINT.md', ('docs/BLUEPRINT.md', 'BLUEPRINT.md', 'docs/Blueprint.md', 'Blueprint.md'), 0.14),
    ('DESIGNSYSTEM.md', ('docs/DESIGNSYSTEM.md', 'DESIGNSYSTEM.md'), 0.10),
    ('README.md', ('README.md', 'docs/README.md'), 0.10),
)
_POLA_LARANGAN_KERAS = re.compile(r'^(#{1,4})\s+.*(?:larangan\s+keras|hard\s+rules?|strict\s+rules?|forbidden|pantangan|prohibited).*$', re.I)
_PROTOKOL_DOKUMEN = (
    'Protokol Dokumen Proyek (Prioritas: SECURITY.md > AGENTS.md > ARCHITECTURE.md > BLUEPRINT.md > DESIGNSYSTEM.md):\n'
    '- Patuhi larangan keras di SECURITY.md & AGENTS.md tanpa pengecualian.\n'
    '- Ikuti milestone aktif di IMPLEMENTATION_STATUS.md; rujuk ARCHITECTURE.md, BLUEPRINT.md, dan DESIGNSYSTEM.md sesuai lapisan yang disentuh.'
)

def _padatkan_markdown(teks: str, batas_karakter: int) -> str:
    baris_bersih: list[str] = []
    total = 0
    kosong_beruntun = 0
    for mentah in teks.splitlines():
        s = mentah.rstrip()
        if not s.strip():
            kosong_beruntun += 1
            if kosong_beruntun > 1:
                continue
        else:
            kosong_beruntun = 0
        if s.lstrip().startswith('<!--'):
            continue
        if total + len(s) + 1 > batas_karakter:
            baris_bersih.append('... [dipadatkan]')
            break
        baris_bersih.append(s)
        total += len(s) + 1
    return '\n'.join(baris_bersih).strip()

def _ekstrak_larangan_keras(teks: str, batas_karakter: int = 750) -> str:
    baris_hasil: list[str] = []
    level_aktif: int | None = None
    for mentah in teks.splitlines():
        m_head = re.match(r'^(#{1,6})\s+', mentah)
        if level_aktif is None:
            m_larang = _POLA_LARANGAN_KERAS.match(mentah.strip())
            if m_larang:
                level_aktif = len(m_larang.group(1))
                baris_hasil.append(mentah.rstrip())
        else:
            if m_head and len(m_head.group(1)) <= level_aktif:
                break
            baris_hasil.append(mentah.rstrip())
    if not baris_hasil:
        return ''
    return _padatkan_markdown('\n'.join(baris_hasil), batas_karakter)

def _cari_dokumen_konstitusi(akar: str, kandidat_rel: tuple[str, ...]) -> str | None:
    for rel in kandidat_rel:
        jalur = os.path.join(akar, *rel.split('/'))
        if os.path.isfile(jalur):
            return rel
    return None

def ringkasan_konstitusi_proyek(project_path: str, max_chars: int = 3200) -> str:
    akar = os.path.abspath(project_path or '.')
    if not os.path.isdir(akar):
        return ''
    ditemukan: list[tuple[str, str, float]] = []
    for label, kandidat_rel, bobot in _SPESIFIKASI_KONSTITUSI:
        rel = _cari_dokumen_konstitusi(akar, kandidat_rel)
        if rel:
            ditemukan.append((label, rel, bobot))
    if not ditemukan:
        return ''
    bagian: list[str] = []
    sisa = max_chars
    if max_chars >= 600:
        bagian.append(_PROTOKOL_DOKUMEN)
        sisa -= len(_PROTOKOL_DOKUMEN) + 2
    for label, rel, bobot in ditemukan:
        if sisa <= 120:
            break
        jalur = os.path.join(akar, *rel.split('/'))
        try:
            with open(jalur, 'r', encoding='utf-8', errors='ignore') as fh:
                isi = fh.read(48_000)
        except OSError:
            continue
        jatah = min(max(180, int(max_chars * bobot)), sisa)
        if label == 'AGENTS.md':
            larangan = _ekstrak_larangan_keras(isi, max(220, int(jatah * 0.45)))
            if larangan:
                jatah_atas = max(180, jatah - len(larangan) - 35)
                ringkas_atas = _padatkan_markdown(isi, jatah_atas)
                judul_larangan = larangan.splitlines()[0].strip()
                if judul_larangan and judul_larangan not in ringkas_atas:
                    ringkas = f'{ringkas_atas}\n\n[Larangan Keras / Hard Rules]\n{larangan}'.strip()
                else:
                    ringkas = ringkas_atas
            else:
                ringkas = _padatkan_markdown(isi, jatah)
        else:
            ringkas = _padatkan_markdown(isi, jatah)
        if ringkas:
            blok = f'### {rel}\n{ringkas}'
            bagian.append(blok)
            sisa -= len(blok) + 2
    return '\n\n'.join(bagian)

