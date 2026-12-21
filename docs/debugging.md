# Debug manual dengan VS Code

Jalankan `uv sync --locked` dari root project. Pastikan ekstensi VS Code Python
dan Python Debugger (debugpy) tersedia. Launcher memakai interpreter Windows
`.venv/Scripts/python.exe`, menjalankan module `bybit_agent.cli`, dan menetapkan
working directory ke root agar Pydantic membaca `.env` lokal.

Buka Run and Debug (Ctrl+Shift+D), pilih profil, pasang breakpoint (F9), lalu F5:

- **Bybit: Analyze pair**: meminta simbol, mengoleksi snapshot baru dan memanggil LLM.
- **Bybit: Analyze snapshot (termasuk Agno)**: meminta ID snapshot tersimpan,
  tidak mengambil data exchange baru, dan memungkinkan step into library Agno/SDK.
  Profil ini tetap memanggil endpoint LLM aktual, bukan replay respons tersimpan.
- **Bybit: Collect snapshot**: hanya koleksi candle/indikator dan simpan SQLite.
- **Bybit: Diagnose Demo account**: memeriksa market dan akun demo secara read-only.

Tidak ada API key di launch.json. Gunakan `.env` yang sudah diisi. Untuk profil
analisis, timeout dinaikkan menjadi 3600 detik dan expiry menjadi 7200 detik sejak
cutoff melalui environment khusus launcher, agar breakpoint tidak langsung membuat
run timeout/expired. Snapshot yang sudah lebih tua dari 2 jam tetap ditolak.
Pengaturan ini hanya untuk debug; command terminal biasa tetap memakai konfigurasi
normal. Jangan gunakan profil debug untuk menilai latency atau freshness produksi.

Lokasi breakpoint yang berguna:

| Tujuan | Fungsi |
|---|---|
| Melihat argumen dan dispatch | cli.main |
| Memeriksa data candle dan indikator | collect_snapshot / closed_frame |
| Melihat prompt dan konfigurasi agent | prompt_text / build_agent |
| Melihat payload tugas/koreksi sebelum dikirim | analyze_snapshot, sebelum agent.arun |
| Memeriksa hasil LLM sebelum validasi | validate_proposal, variabel output.content |
| Memeriksa hasil tools | SnapshotTools._result |
| Memeriksa SQL/audit final | finish_analysis_run |

Gunakan F10 untuk step over, F11 untuk step into, dan Shift+F11 untuk step out.
Lihat [peta fungsi dan panduan modifikasi](code-navigation.md) untuk rantai lengkap.
