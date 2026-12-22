# Panduan penggunaan dan alur agent

Dokumen ini merangkum implementasi saat ini. Mulai dari pemeriksaan koneksi,
lanjutkan ke preview ranking, lalu aktifkan eksekusi Demo bila hasilnya siap.
Perintah PowerShell dijalankan dari root project.

## Menyiapkan dan memeriksa koneksi

```powershell
uv sync --locked
uv run --locked bybit-agent diagnose --account
uv run --locked bybit-agent diagnose --llm
```

Isi kredensial lokal mengikuti `.env.example`. Bybit memakai
`BYBIT_DEMO_API_KEY` dan `BYBIT_DEMO_API_SECRET`. Rute OpenAI-compatible memakai
`LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_MODEL_ID`, dan `LLM_API_KEY` sesuai
[panduan konfigurasi LLM](agent-analysis.md). Konfigurasi dimuat ulang ketika
proses dimulai. Restart proses continuous setelah mengubah `.env` atau kode.

`diagnose --account` membaca market dan akun Demo. `diagnose --llm` meminta
respons JSON kecil melalui Agno tanpa mengakses Bybit atau menyimpan jurnal.
Output probe mencantumkan status, model, durasi, jumlah request, timeout analisis,
dan timeout ranking. Probe sukses membuktikan rute merespons permintaan kecil.
Analisis candle dan ranking tetap perlu diuji sendiri.

## Memindai dan memantau beberapa pair

```powershell
uv run --locked bybit-agent scan --top 5
uv run --locked bybit-agent watch --top 5
uv run --locked bybit-agent watch --top 5 --analyze
```

Scanner menyaring perpetual USDT aktif menurut turnover, rentang harga, dan
spread. Shortlist diurutkan dengan gabungan peringkat ketiga ukuran tersebut.
BTC, ETH, dan SOL dikecualikan secara default lewat `schedule.exclude_bases`.
Pengaturan itu berlaku pada scan otomatis. Pair manual tetap dapat dipilih.

`watch` menggunakan WebSocket publik untuk harga beberapa pair dan memperbarui
shortlist secara berkala. Dengan `--analyze`, penutupan candle 15m memicu analisis.
Perintah ini tidak membuka posisi. `run-demo --scan --continuous` memindai ulang
setiap siklus penutupan 15m dan memakai jalur eksekusi REST. Streaming tampilan
harga dan loop eksekusi tersedia sebagai perintah terpisah.

## Preview pemilihan peluang

```powershell
uv run --locked bybit-agent run-demo --scan --top 3 --dry-run
uv run --locked bybit-agent history --limit 20
```

Preview membutuhkan kredensial baca akun Demo dan konfigurasi LLM. Preview
menyimpan snapshot, audit analisis, keputusan valid, dan event ke SQLite.
Event preview memakai jenis terpisah dari event entry sehingga tidak menghabiskan
kesempatan entry candle yang sama. Preview juga tidak memperbarui batas rugi harian.

```mermaid
flowchart TD
    A[CLI dan konfigurasi] --> B[Scan market dan pilih shortlist]
    B --> C[Periksa akun Demo setiap kandidat]
    C --> D[Ambil dan simpan snapshot candle]
    D --> E[Siapkan tren, candle, indikator dan harga pasar]
    E --> F[Agno mengusulkan LONG, SHORT atau WAIT]
    F --> G[Validasi schema, bukti, angka EMA dan expiry]
    G --> H[Periksa risiko, harga terbaru dan ukuran posisi]
    H --> I{Jumlah kandidat lolos}
    I -->|0| J[Catat alasan dan akhiri siklus]
    I -->|1| K[Pilih satu pair]
    I -->|Lebih dari 1| L[Agno ranking memilih satu atau WAIT]
    L -->|SELECT| K
    L -->|WAIT atau gagal| J
    K --> M{Mode}
    M -->|dry-run| N[Catat hasil preview]
    M -->|Demo terkonfirmasi| O[Periksa ulang lalu eksekusi dan pantau]
```

Cabang ranking yang menghasilkan WAIT mengakhiri siklus tanpa pemilihan entry.
Analisis model kandidat dapat berjalan bersamaan, dibatasi
`schedule.analysis_concurrency`. Pembacaan REST pada tahap shortlist dilindungi
lock. Satu siklus memilih maksimal satu pair. Istilah peluang terbaik berarti
pilihan agent dari kandidat yang lolos saat itu, tanpa jaminan keuntungan.

## Data dan tanggung jawab agent

Engine mengambil 500 candle tertutup untuk masing-masing timeframe 15m, 1h,
dan 4h. Data ini memberi konteks EMA200 lintas hari. pandas-ta menghitung EMA20,
EMA200, RSI14, dan ATR14. Snapshot dibekukan di SQLite bersama hash identitasnya.

Pada `run-demo --scan`, `schedule.prefetch_evidence=true` secara default.
Aplikasi memanggil `get_trend_context`, `get_candles` untuk 50 candle 15m,
20 candle 1h dan 20 candle 4h, `get_indicators` untuk 15m, `get_recent_decisions`
untuk maksimal lima keputusan simbol sebelumnya, dan `get_market_context` untuk
bid, ask, mark serta funding. Agent menerima bukti dan ID melalui prompt
`entry_scan_v4.md`.
Jalur ini mengurangi pertukaran tool calling lewat provider.

`analyze-once` memakai prompt `entry_v3.md` dan agent memanggil tools baca snapshot.
Tools tersebut membaca data yang sudah dibekukan oleh aplikasi. Daftar kontraknya
tersedia di [dokumentasi tools](read-only-tools.md).

Agent menentukan arah, alasan, entry acuan, stop loss, take profit, serta durasi
holding. Aplikasi memvalidasi enam perbandingan harga terhadap EMA dan rujukan
bukti. Respons invalid tertentu mendapat satu kesempatan koreksi dalam anggaran
waktu yang sama. Keputusan valid disimpan sebagai JSON bertipe Pydantic.
Keputusan WAIT memiliki field rencana bernilai null.

Risk engine menghitung jumlah kontrak dan leverage, lalu memeriksa biaya,
spread, deviasi harga, margin, serta batas risiko. Detail perhitungan ada di
[panduan operasi](operasi-demo.md#ukuran-posisi-dan-leverage).
Ranker menerima proposal dan metrik yang lolos pemeriksaan. Ranker dapat
mengurutkan semua kandidat atau memilih WAIT dan tidak mempunyai akses broker.

## Eksekusi Demo

Aktifkan `TRADING_EXECUTION__DEMO_ENABLED=true` dalam konfigurasi lokal,
lalu gunakan konfirmasi eksplisit pada command.

```powershell
uv run --locked bybit-agent run-demo --scan --top 3 --confirm-demo
uv run --locked bybit-agent run-demo --scan --top 3 --confirm-demo --continuous
```

Pilih salah satu perintah sesuai kebutuhan satu siklus atau berulang.
`--dry-run` dan `--confirm-demo` tidak dapat digabung. Akun harus memenuhi
preflight Cross dan one-way. Sebelum submit, aplikasi memeriksa ulang keputusan,
akun, harga, serta risiko. Engine menyimpan intent, mengatur leverage bila perlu,
mengirim market order dengan SL/TP, lalu memverifikasi fill dan proteksi.
Pemantauan berikutnya menggabungkan pemeriksaan tetap dengan review HOLD/CLOSE.

Ctrl+C menghentikan proses lokal. Posisi dan order yang sudah ada tetap perlu
dipantau. Periksa kondisi dengan perintah berikut menggunakan database yang sama.

```powershell
uv run --locked bybit-agent reconcile
```

`reconcile --confirm-demo` melanjutkan pengelolaan dan dapat mengubah order atau
menutup posisi. Hasil submit yang belum jelas harus direkonsiliasi melalui intent
yang sama. Lihat [pemulihan eksekusi](operasi-demo.md#siklus-eksekusi-demo).

## Membaca error dan hasil siklus

| Field atau kode | Arti dan pemeriksaan berikutnya |
|---|---|
| `stage=preflight`, `InvalidNonce` | Permintaan akun gagal pada pemeriksaan waktu. Pembaca GET dapat menyinkronkan waktu CCXT dan mencoba sekali lagi dalam anggaran retry. Periksa `clock_resyncs` dan koneksi bila berulang. |
| `PROVIDER_RUN_INCOMPLETE` | Agno tidak menyelesaikan run. Periksa `provider_failure`, `provider_http_codes`, durasi dan jumlah request bila tersedia. Kode ini sendiri belum menjelaskan akar masalah. |
| `ANALYSIS_TIMEOUT` | Batas waktu analisis habis. Jalankan `diagnose --llm` untuk memeriksa latensi rute. |
| `INVALID_OUTPUT` | Respons tidak memenuhi kontrak keputusan atau validasi bukti. Periksa audit berdasarkan `run_id`. |
| `EXPIRED` atau `WINNER_EXPIRED` | Keputusan melewati masa berlaku sebelum dapat digunakan. |
| `NO_ELIGIBLE_CANDIDATES` | Semua kandidat gagal, ditolak, menghasilkan WAIT, atau sudah diproses. Baca event per pair untuk sebabnya. |
| `ONLY_ELIGIBLE_CANDIDATE` | Satu rencana lolos sehingga tidak perlu memanggil model ranking. |
| `DUPLICATE` | Event candle itu sudah diklaim dalam database yang sama. |
| `RECOVERY_REQUIRED` | Status intent atau posisi perlu diperiksa dan direkonsiliasi. |

`history` membaca jurnal SQLite. Event lama tidak memperoleh rincian diagnostik
baru secara retroaktif. Analisis yang gagal tersimpan pada `analysis_runs` dan
tidak menerbitkan keputusan pada `decisions`.

Default kode untuk analisis adalah 60 detik, TTL rencana 90 detik sejak cutoff,
dan ranking 20 detik. Nilai lokal dapat berbeda karena konfigurasi.
`diagnose --llm` menampilkan batas waktu efektif analisis dan ranking.
Analisis dan ranking berbagi sisa masa berlaku rencana. Respons probe yang lebih
lambat daripada anggaran ranking menunjukkan bahwa rute perlu ditinjau sebelum
menjalankan siklus. Menaikkan timeout analisis saja tidak memperpanjang TTL.

Pada 21 Desember 2026 probe memerlukan sekitar 73 detik dan scan mencapai
timeout 120 detik. Pada 22 Desember, probe melalui rute yang sama selesai dalam
3,2 detik dan satu scan berhasil memilih kandidat. Latensi bisa berubah.
Lihat [catatan verifikasi](../NEXT_STEPS.md) untuk cakupan pengujian.

## Evaluasi dan lokasi kode

Gunakan [panduan holdout, forward dan refleksi](eksperimen-forward.md)
untuk mengukur hasil pemenang ranking secara terpisah dari keputusan manual.
Review posisi memakai batas tersendiri `analysis.max_review_output_tokens`
sebesar 4096 secara default. Analisis entry memakai batas 5000 token per request.
Jika `provider_failure=OUTPUT_TOKEN_LIMIT`, provider memotong respons pada
batas token. Periksa `TRADING_ANALYSIS__MAX_OUTPUT_TOKENS` untuk entry dan
`TRADING_ANALYSIS__MAX_REVIEW_OUTPUT_TOKENS` untuk review. Menambah batas
dapat menambah biaya dan waktu respons. Timeout dan TTL tetap berlaku.

```powershell
uv run --locked bybit-agent evaluate
uv run --locked bybit-agent report
```

Evaluasi memakai keputusan tersimpan dan candle 1m dengan asumsi biaya dan
aturan simulasi yang dijelaskan pada [panduan operasi](operasi-demo.md).
Metrik mencakup PnL neto, win rate, expectancy, profit factor dan drawdown.
Hasil simulasi bergantung pada asumsi fill, biaya dan urutan sentuhan SL/TP.

| Kebutuhan modifikasi | Lokasi awal |
|---|---|
| Entrypoint dan pilihan command | `cli.main`, `commands.parse_args`, `commands.dispatch` |
| Siklus scan dan ranking | `scheduler.schedule`, `cycle`, `ranked_cycle` |
| Pengambilan data dan analisis shortlist | `scheduler.analyze_shortlist`, `candle_snapshot`, `analyze_candle` |
| Penyaringan dan pemilihan proposal | `opportunities.screen`, `opportunities.choose` |
| Request model, audit dan validasi | `agent/analysis.py`, `agent/factory.py`, `agent/schemas.py` |
| Prompt scan dan ranking | `agent/prompts/entry_scan_v4.md`, `ranking_v1.md` |
| Ukuran posisi dan leverage | `risk/engine.py`, `risk/calculator.py` |
| Submit dan monitoring | `execution/engine.py`, `execution/monitor.py` |
| Diagnostik rute model | `agent/probe.py` |
| Eksperimen dan laporan per periode | `evaluation/experiment.py`, `evaluation/forward.py` |
| Biaya, hasil Demo, refleksi | `evaluation/quality.py`, `agent/reflection.py` |

Lanjutkan ke [navigasi fungsi](code-navigation.md) untuk rantai pemanggilan rinci.
Diagram Archify yang tertaut di dokumentasi lama merekam alur analisis awal.
Diagram Mermaid pada panduan ini mencakup jalur scan dan ranking terbaru.
