# Panduan Standar Dokumen Proyek (Project Docs Guide)

Dokumen ini menetapkan tata letak standar **7 dokumen konstitusi proyek** agar direktori root tetap rapi sekaligus kompatibel dengan standar *coding agent* modern (Orion, Claude Code, Cursor, dan sejenisnya).

---

## 1. Tata Letak Standar 7 Dokumen

### Direktori Root (`/`)
Hanya dua dokumen utama yang wajib berada di root agar *agent* maupun kontributor baru langsung menemukan titik masuk dan aturan kerja proyek:
1. **`README.md`** — Gambaran umum proyek, arsitektur ringkas, prasyarat lingkungan, cara instalasi, dan perintah menjalankan aplikasi/tes.
2. **`AGENTS.md`** *(atau alias `CLAUDE.md`)* — Konstitusi operasional *coding agent*: konvensi kode, struktur folder, perintah verifikasi (`pytest`, `npm test`, `lint`), alur kerja *sub-agent*, serta bagian **Larangan Keras / Hard Rules** di bagian bawah dokumen.

### Direktori `docs/`
Lima dokumen spesifikasi mendalam disimpan di dalam `docs/` agar root tidak penuh:
3. **`docs/SECURITY.md`** — Kebijakan keamanan, penanganan kredensial/`.env`, kontrol akses, validasi input, dan larangan keras terkait privasi/keamanan.
4. **`docs/ARCHITECTURE.md`** — Desain arsitektur sistem, batas modul, skema database, kontrak API/SSE, dan keputusan teknis utama.
5. **`docs/BLUEPRINT.md`** — Spesifikasi fungsional produk, daftar fitur berbasis ID milestone, alur pengguna (*user flow*), dan kriteria penerimaan (*acceptance criteria*).
6. **`docs/IMPLEMENTATION_STATUS.md`** — Status progres aktual per milestone (selesai, berjalan, tertunda), catatan regresi, dan langkah berikutnya yang harus dikerjakan.
7. **`docs/DESIGNSYSTEM.md`** — Token visual (warna, tipografi, spasi), standar komponen UI, responsivitas, dan aturan konsistensi antarmuka.

---

## 2. Hierarki Prioritas & Cara Orion Memakainya

Jika terjadi perbedaan atau konflik instruksi antar-dokumen, Orion menerapkan urutan otoritas berikut dari tertinggi ke terendah:

```text
SECURITY.md > AGENTS.md > ARCHITECTURE.md > BLUEPRINT.md > DESIGNSYSTEM.md
```

| Dokumen | Peran Utama bagi Orion | Kapan Dibaca & Diperbarui |
| :--- | :--- | :--- |
| **`SECURITY.md`** | Penjaga batas keamanan mutlak (auth, rahasia, sanitasi, izin eksekusi). | Dibaca otomatis di awal sesi; diperbarui saat kebijakan keamanan berubah. |
| **`AGENTS.md`** | Aturan eksekusi harian, standar testing, dan bagian **Larangan Keras** (seperti larangan penggunaan API tertentu). | Dibaca otomatis di awal sesi (termasuk ekstraksi khusus bagian Larangan Keras); diperbarui saat SOP proyek berubah. |
| **`ARCHITECTURE.md`** | Peta struktur modul dan kontrak antar-layanan agar perubahan tidak merusak batas arsitektur. | Dibaca sebelum *refactoring* atau menambah endpoint/layanan baru; diperbarui setelah perubahan struktur sistem. |
| **`BLUEPRINT.md`** | Sumber kebenaran spesifikasi fitur dan ID kebutuhan bisnis/teknis. | Dibaca sebelum merancang atau mengimplementasikan fitur baru; diperbarui jika ruang lingkup fitur direvisi. |
| **`IMPLEMENTATION_STATUS.md`** | Penentu konteks progres terakhir agar Orion langsung melanjutkan pekerjaan tanpa mengulang langkah yang sudah hijau. | Dibaca otomatis di awal sesi; **wajib diperbarui** setiap kali satu milestone selesai diverifikasi. |
| **`DESIGNSYSTEM.md`** | Panduan konsistensi visual saat menyentuh file UI/styling. | Dibaca sebelum memodifikasi komponen antarmuka atau CSS; diperbarui saat token/komponen dasar ditambah. |
| **`README.md`** | Orientasi cepat struktur repositori, dependensi, dan titik masuk utama. | Dibaca saat inisialisasi proyek; diperbarui saat fitur utama atau cara menjalankan proyek berubah. |

---

## 3. Tingkat Kelengkapan Berdasarkan Skala Proyek

* **Proyek Kecil / Utilitas / Skrip:** Cukup menyediakan **`README.md`** dan **`AGENTS.md`** di root.
* **Proyek Aplikasi Menengah hingga *Full-Stack*:** Gunakan **7 dokumen lengkap** (2 di root + 5 di `docs/`).

---

## 4. Kompatibilitas Mundur (Root & `docs/`)

Pemindai konstitusi Orion (`ringkasan_konstitusi_proyek` di `backend/app/services/project_facts.py`) memeriksa **direktori root maupun folder `docs/`** secara otomatis:
* Proyek lama yang masih menaruh `SECURITY.md`, `ARCHITECTURE.md`, `BLUEPRINT.md`, `IMPLEMENTATION_STATUS.md`, atau `DESIGNSYSTEM.md` langsung di root **tetap terbaca penuh** tanpa perlu dipindahkan secara paksa.
* Jika file dengan nama yang sama ditemukan di kedua lokasi, lokasi standar pada panduan ini (`README.md` & `AGENTS.md` di root; 5 dokumen spesifikasi di `docs/`) diprioritaskan.
