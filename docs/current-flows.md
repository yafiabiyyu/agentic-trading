# Alur analisis dan operasi

Dokumen ini merinci tiga command awal untuk analisis. [Panduan agent](panduan-agent.md)
memuat alur scan, ranking, eksekusi dan diagnostik terbaru. [Panduan operasi](operasi-demo.md)
menjelaskan jadwal, evaluasi, risiko, eksekusi Cross dan rekonsiliasi Demo.

## Diagram Archify per 17 Desember 2026

Mulai dari **[alur CLI interaktif](../.archify/workflow-mvp-20261217-152524/alur-cli.html)**.
Node snapshot dan analyze-once memiliki tautan menuju diagram detail.

| Diagram | Pertanyaan yang dijawab |
|---|---|
| [Alur CLI](../.archify/workflow-mvp-20261217-152524/alur-cli.html) | Apa perbedaan diagnose, snapshot dan analyze-once? |
| [Koleksi data](../.archify/workflow-mvp-20261217-152524/koleksi-data.html) | Bagaimana candle diambil, divalidasi, dihitung dan disimpan? |
| [Siklus tools](../.archify/workflow-mvp-20261217-152524/siklus-tools.html) | Data apa yang dibaca agent dan bagaimana buktinya dibekukan? |
| [Keputusan agent](../.archify/workflow-mvp-20261217-152524/keputusan-agent.html) | Bagaimana LONG/SHORT/WAIT divalidasi, dikoreksi dan diaudit? |
| [Peta pemanggilan fungsi](../.archify/tree-code-navigation-20261217-153541/peta-kode.html) | Dari entry point, fungsi apa dipanggil dan file mana yang diubah? |

Panduan modifikasi beserta rantai helper ada di [navigasi kode](code-navigation.md).

Diagram menggunakan bahasa Indonesia; kontrol Viewer dan HTML language memakai
fallback English. File HTML berdiri sendiri dan dapat dibuka lokal; diagram
detail perlu tetap berada dalam folder yang sama untuk navigasi antarhalaman.

Diagram dibuat sebelum commit Git awal. Rujukan pada diagram adalah file
lokal yang ditinjau, bukan bukti commit-pinned Archify. Identitas bytes sumber
dicatat di [source-manifest.json](../.archify/workflow-mvp-20261217-152524/source-manifest.json).
Candidate JSON yang dapat diedit berada di folder yang sama dengan diagram.
Tidak ada isi `.env`, key, saldo akun, atau payload database runtime dalam artefak.

## 1. Masuk melalui CLI dan konfigurasi

`uv run bybit-agent` menjalankan entry point `cli.main`. Settings dimuat dengan
urutan prioritas CLI > environment > `.env` > TOML terpilih > default. Kontrak
konfigurasi memakai Pydantic/pydantic-settings. Secret Bybit dan LLM tidak masuk
serialisasi konfigurasi untuk audit.

- `diagnose`: validasi market dan cetak kontrak/presisi/limits. `--account`
  menambahkan saldo, posisi/order, margin mode, position mode dan leverage.
- `snapshot`: koleksi satu simbol dan simpan data. `--account` membekukan juga
  ringkasan akun untuk tools agent.
- `analyze-once`: validasi konfigurasi LLM lebih dulu, ambil snapshot baru, lalu
  analisis sekali. `--account` bersifat opsional.
- `analyze-once --snapshot-id ID`: baca snapshot tersimpan tanpa request exchange;
  ID harus masih fresh dan tidak bisa digabung dengan `--symbol`/`--account`.

Default satu pair BTC/USDT:USDT. `--symbol "ZEC/USDT:USDT"` mengganti pair untuk
satu run. Gunakan `schedule --scan --continuous` untuk analisis berkala atau
[`watch --top 5`](operasi-demo.md#streaming-beberapa-pair) untuk melihat harga
beberapa pair lewat WebSocket dan memilih apakah Agno ikut menganalisis.

Sumber: [CLI](../src/bybit_agent/cli.py), [settings](../src/bybit_agent/config.py),
[entry point dan dependency](../pyproject.toml).

## 2. Data pasar dan akun

Adapter read-only mengaktifkan demo CCXT, lalu menetapkan public GET ke `api.bybit.com`
dan private GET ke `api-demo.bybit.com`. Method selain GET, endpoint di luar
allowlist, atau host yang salah ditolak pada tahap signing. Tidak ada pengubahan
mode akun, margin, leverage, atau order.

Collector mengambil cutoff waktu server sekali. Untuk 15m/1h/4h:

1. Tentukan awal jendela 500 candle closed dan baca cache SQLite.
2. Cache belum lengkap: fetch jendela penuh. Cache lengkap: fetch mulai dua candle
   sebelum last closed, dibatasi awal jendela terbaru.
3. Gabungkan cache dan hasil fetch menurut timestamp; data fetch memperbarui overlap.
4. Abaikan forming candle. Validasi >=500 closed, alignment, kontinuitas dan
   keberadaan candle closed terbaru. Gap atau data invalid menghentikan koleksi.
5. Hitung ulang EMA20/200, RSI14, ATR14 pada 500 closed terakhir.
6. Buat trend context: posisi terhadap EMA200, distance %, perubahan EMA200 selama
   10 candle dan jumlah crossing dalam 20 transisi terakhir.

Jika `--account` aktif, ambil kondisi akun dan catat `observed_at`. `cutoff` adalah
batas candle; `collected_at` menandai akhir koleksi. Ketiga timestamp ini tidak
menjamin snapshot exchange yang atomik. Akun yang tidak diambil bernilai null.

Sumber: [adapter](../src/bybit_agent/exchange/bybit_ccxt.py),
[collector](../src/bybit_agent/market/snapshots.py), [model data](../src/bybit_agent/domain/models.py).

## 3. Persistence, migrasi dan replay

| Tabel fisik | Kolom | Fungsi |
|---|---|---|
| candles | exchange, symbol, timeframe, timestamp_ms, open, high, low, close, volume, observed_at | Cache OHLCV; PK gabungan empat kolom pertama |
| market_snapshots | id, cutoff, payload | Snapshot JSON immutable; PK id = SHA256 payload |
| decisions | id, snapshot_id, symbol, available_at, payload | Keputusan tervalidasi; PK id, index symbol/available_at |
| analysis_runs | id, snapshot_id, status, payload | Lifecycle dan bukti analisis; PK id |

Referensi snapshot_id merupakan hubungan logis; SQL saat ini tidak mendeklarasikan
foreign-key constraints. Harga/volume candle disimpan sebagai decimal string.
Payload snapshot dan candle cache disimpan dalam satu transaksi. Upsert hanya
menerima observasi yang setidaknya sama baru; snapshot sebelumnya tidak diubah.
Cache bukan sumber replay historis karena dapat menerima koreksi kemudian.

Migrasi database: versi 0 membuat snapshots; versi 2 menambahkan candle/decisions
dan backfill candle snapshot lama; versi 3 menambahkan analysis_runs. Versi 4 menambahkan tabel untuk jadwal, risiko, evaluasi dan intent. Versi 5 menambahkan eksperimen, hasil model pembanding, refleksi dan sampel posisi. Payload
snapshot berversi terpisah: schema 2/3 dapat dibaca tools, schema 1 perlu recollection.

Sumber: [database dan transaksi](../src/bybit_agent/storage/database.py).

## 4. Tools dan konteks sesi agent

SnapshotTools mengikat satu snapshot ID/simbol, menyalin data ke memori privat,
dan memuat maksimal 20 keputusan simbol yang sama dengan available_at <= cutoff.
Isi sesi tidak berubah ketika cache atau jurnal kemudian diperbarui.

| Tool | Batas input | Hasil |
|---|---|---|
| get_trend_context | Tanpa argumen | Tren, measurements dan ema_checks setiap timeframe |
| get_market_context | Tanpa argumen, jika tersedia | Bid, ask, mark, funding dan timestamp hasil pembacaan ketika preflight atau review |
| get_candles | TF 15m/1h/4h; limit 1–100 | Closed OHLCV, oldest first |
| get_indicators | TF 15m/1h/4h | Nilai indikator, parameter dan jumlah source candle |
| get_account_state | Tanpa argumen | available/not_collected dan ringkasan akun |
| get_recent_decisions | limit 1–20 | Riwayat keputusan yang telah tersedia pada cutoff |

Output selalu memuat evidence_id, snapshot_id, symbol, cutoff, collected_at dan
data. Agno mendapat JSON string dari wrapper callable; pemanggilan langsung
Python mendapat dict tervalidasi. Evidence ID dibuat dari hash snapshot/tool/data.
Hasil pemanggilan sukses dicatat pada sesi untuk validasi dan audit. Tool calls
tidak melakukan jaringan atau menulis database; inisialisasi sesi memuat data
melalui repository yang juga dapat menjalankan migrasi schema.

Sumber: [tools dan kontrak output](../src/bybit_agent/agent/tools.py).

## 5. Analisis dan keputusan

Setelah konfigurasi LLM valid, aplikasi menolak snapshot masa depan, expired,
atau tanpa ketiga timeframe. Penolakan awal terjadi sebelum analysis_runs dibuat.
Setelah lolos, aplikasi membuat run ID, bind tools, lalu menyimpan status RUNNING.

Agno memakai EvidenceFirstChat/OpenAILike melalui Chat Completions OmniRoute.
Pada `run-demo --scan`, aplikasi secara default menyiapkan bukti tren, 50 candle
15m, 20 candle 1h, 20 candle 4h, indikator 15m, maksimal lima keputusan simbol
sebelumnya, dan konteks harga serta funding sebelum memanggil model melalui
`entry_scan_v4`. Setiap ID bukti wajib dikutip tepat sekali. Harga entry mengikuti ask untuk LONG dan bid untuk SHORT. Lihat juga [kontrol eksekusi, watchdog dan penguncian ledger](pengamanan-demo.md).
Validasi bukti dan angka tetap berlaku. Penjelasan tool calling berikut berlaku
pada jalur analisis manual, atau saat prefetch scan dinonaktifkan.
Adapter meminta tool use wajib sampai konteks tren, candle 15m dan indikator 15m
tersedia, serta menunda response_format selama fase itu. Model boleh memakai
tools opsional dalam sisa budget. Endpoint/model yang mengabaikan tool calling
tetap bisa gagal; adapter tidak menggantikan validasi hasil.

Respons diperiksa dengan EntryDecision:

- action hanya LONG, SHORT atau WAIT; thesis_summary, evidence_ids dan invalidation wajib.
- LONG wajib stop < entry < target; SHORT wajib target < entry < stop.
- LONG/SHORT wajib holding time; WAIT wajib semua field plan null.
- Tools wajib harus benar-benar dipanggil; semua evidence_ids harus ada pada sesi.
- Agent harus menyertakan bukti tren dan enam perbandingan close terhadap EMA yang sesuai [validasi angka](agent-analysis.md#validasi-angka).

ID/simbol/timestamp, expiry dan metadata versi ditetapkan aplikasi, bukan model.
Keputusan yang valid masih berupa usulan: belum melewati sizing/risk engine,
pemeriksaan live quote/spread, atau validasi eksekusi.

Sumber: [factory dan routing tools](../src/bybit_agent/agent/factory.py),
[kontrak keputusan](../src/bybit_agent/agent/schemas.py),
[prompt](../src/bybit_agent/agent/prompts/entry_v3.md),
[runner dan validasi](../src/bybit_agent/agent/analysis.py).

## 6. Koreksi respons dan kegagalan

Jika schema, bukti tren atau perbandingan EMA gagal setelah tools wajib tersedia,
model mendapat satu kesempatan koreksi. Input koreksi berisi schema, validation
issues, allowed evidence IDs dan hasil tools yang sama. Koreksi tidak mengubah
harga/action secara deterministik dan tidak mengubah error menjadi WAIT.

Seluruh run dan koreksi berbagi timeout default 60 detik dan expiry 90 detik sejak
cutoff. Maksimal 8 successful tool calls pada sesi; framework juga membatasi tool
calls. Batas output default 5000 token berlaku per request analisis dan 4096 untuk review.
Kegagalan transien provider (timeout, koneksi, 429, HTTP 5xx) diulang maksimal
`analysis.max_provider_retries` (default 1) dengan jeda berlipat yang harus muat
dalam sisa anggaran; audit mencatat `provider_retries`. Token yang dilaporkan
provider dicatat harian di `llm_usage`; bila `analysis.daily_token_budget` diisi
dan batas tercapai, alur LLM berikutnya ditolak `LLM_BUDGET_EXHAUSTED` dan alert dicatat.

| Kondisi | Hasil |
|---|---|
| Config atau snapshot awal invalid | Error awal; belum ada run record |
| Hasil valid dan belum expired | SUCCEEDED dan satu keputusan |
| Invalid schema/evidence pertama | Satu koreksi dalam sisa waktu |
| Invalid kedua atau required tools hilang | FAILED; tidak ada keputusan |
| Timeout analisis | TIMEOUT; tidak ada keputusan |
| Provider/runtime error atau output incomplete | FAILED; tidak ada keputusan (setelah retry transien terbatas) |
| Total token harian mencapai `analysis.daily_token_budget` | Alur LLM baru ditolak `LLM_BUDGET_EXHAUSTED`; alert dicatat |
| Hasil melewati expiry | FAILED dengan EXPIRED |
| Proses dihentikan paksa | Dapat meninggalkan RUNNING; gunakan `recover` untuk run yang melewati timeout dan masa tenggang |

Sumber: [validasi dan koreksi](../src/bybit_agent/agent/analysis.py).

## 7. Audit dan evaluasi yang tersedia

Sukses: publikasi keputusan dan update analysis_runs berlangsung dalam satu
transaksi. Gagal: simpan audit tanpa insert decisions. Audit mencakup attempts,
validation issues, tool results, model ID yang diminta, prompt/config hash,
konfigurasi tanpa secrets, versi package dan durasi. Error CLI tidak menyertakan
raw input Pydantic atau raw error provider; Agno telemetry dimatikan.

Audit baru menjumlahkan token yang dilaporkan oleh setiap attempt dan mencatat
durasi request serta error tool. Gunakan `evaluate` dan `report` untuk
[simulasi, perbandingan dengan EMA200 dan metrik per versi](operasi-demo.md).
Lihat [eksperimen forward](eksperimen-forward.md) untuk biaya LLM, pembanding EMA200,
perbandingan model sebelumnya dan refleksi opsional.
