# Analisis Agno dengan OpenAI Like melalui OmniRoute

## Konfigurasi

Tambahkan field ini pada `.env` lokal yang sudah berisi key Bybit Demo.
Jangan menimpa key Bybit yang sudah ada. Nilai model harus sama dengan ID yang
tersedia di instalasi OmniRoute kamu, bukan nama tampilan yang ditebak.

```dotenv
LLM_PROVIDER=omniroute
LLM_BASE_URL=http://localhost:20128/v1
LLM_MODEL_ID=isi_model_id_dari_omniroute
LLM_API_KEY=isi_key_omniroute_lokal
LLM_STRUCTURED_OUTPUTS=false
```

URL di atas contoh default lokal OmniRoute; sesuaikan host/port instalasimu.
Gunakan API root `/v1`, bukan `/v1/chat/completions`. Model dipanggil melalui
Agno `OpenAILike` dan SDK OpenAI Chat Completions. Routing beberapa provider
ditangani OmniRoute; aplikasi memilih model/route lewat `LLM_MODEL_ID`.
`openai_like` dan `openai_compatible` memakai adapter yang sama. Untuk OpenAI langsung,
gunakan `openai` dengan `LLM_BASE_URL` kosong.
Endpoint remote menggunakan HTTPS; HTTP diterima untuk localhost/loopback.
URL tidak boleh memuat credential, query, atau fragment.

Analisis manual memerlukan dukungan function/tool calling. Review posisi
menerima bukti yang sudah disiapkan aplikasi.
Default menggunakan JSON mode
dan validasi Pydantic lokal. Set `LLM_STRUCTURED_OUTPUTS=true` jika route/model
mendukung native JSON Schema beserta tool calling. Tidak ada fallback otomatis
ke provider lain di aplikasi; kemampuan fallback gateway mengikuti konfigurasimu.

## Parameter model

Mulai dengan satu pengaturan di `.env`, misalnya `LLM_TEMPERATURE=0.2`.
Restart proses agar perubahan terbaca. Jalankan `uv run --locked bybit-agent diagnose --llm`
untuk memeriksa rute tanpa akses Bybit. Field `generation` menunjukkan parameter
yang diminta aplikasi. Provider dapat mengabaikan atau menolak opsi tertentu.

| Variabel | Fungsi dan batas aplikasi |
|---|---|
| `LLM_TEMPERATURE` | Variasi respons, 0 sampai 2. Nilai rendah cenderung lebih konsisten. |
| `LLM_TOP_P` | Membatasi pilihan token berdasarkan probabilitas kumulatif, lebih dari 0 hingga 1. Uji terpisah dari temperature. |
| `LLM_FREQUENCY_PENALTY` | Penalti berdasarkan frekuensi token, −2 sampai 2. |
| `LLM_PRESENCE_PENALTY` | Penalti untuk token yang sudah pernah muncul, −2 sampai 2. |
| `LLM_SEED` | Bilangan bulat jika provider mendukung. Hasil dapat tetap berbeda. |
| `LLM_REASONING_EFFORT` | Pilihan sesuai model, misalnya `low`, `medium`, atau `high`. Beberapa kombinasi dengan sampling bisa ditolak. |

Nilai kosong atau variabel yang tidak diisi diabaikan. Nilai nol yang valid tetap
dikirim. Pengaturan berlaku untuk analisis, ranking, review, refleksi, model
pembanding dan probe. Eksperimen mengunci parameter ini saat didaftarkan.
Perubahan memerlukan nama eksperimen baru. Lihat [referensi Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
untuk perilaku API OpenAI. Dukungan model di balik OmniRoute dapat berbeda.

## Menjalankan

```powershell
uv sync --locked
uv run bybit-agent diagnose --llm
uv run bybit-agent analyze-once --config configs/demo.example.toml
# Opsional: sertakan snapshot kondisi akun Demo sebagai tool data untuk LLM.
uv run bybit-agent analyze-once --config configs/demo.example.toml --account
```

`diagnose --llm` menguji respons JSON kecil lewat Agno tanpa menghubungi Bybit
atau menulis jurnal. Perintah ini memakai kuota model. Bandingkan
`duration_seconds` dengan batas analisis dan pemeringkatan. Hasil `SUCCEEDED`
hanya memastikan rute menjawab permintaan kecil saat itu. Analisis penuh juga
memerlukan bukti, validasi dan waktu yang cukup.

Tanpa `--account`, hanya data pasar yang dikumpulkan; tool akun mengembalikan
`not_collected`. Dengan flag tersebut, ringkasan kondisi akun dapat terkirim ke
provider model melalui hasil tool, tetapi API secret Bybit tidak pernah diberikan.

Secara default CLI mengambil snapshot baru, lalu menjalankan analisis sekali.
Untuk jadwal berkala, lihat [panduan operasi](operasi-demo.md). Contoh memakai snapshot baru:

```powershell
uv run bybit-agent analyze-once --snapshot-id ID_SNAPSHOT
```

Mode snapshot ID tidak mengakses exchange dan tidak menerima `--account` atau
`--symbol`. Konfigurasi LLM dan storage tetap bisa dipilih dengan `--config`.
Snapshot yang kedaluwarsa ditolak; gunakan snapshot baru untuk analisis baru.
Jika jam Bybit sedikit lebih maju saat pengumpulan selesai, aplikasi menunggu
maksimal dua detik sebelum mencatat waktu lokal. Jika waktu lokal masih tertinggal,
pengumpulan berhenti dan aplikasi meminta pemeriksaan sinkronisasi jam.

## Analisis kandidat run-demo --scan

Dengan `schedule.prefetch_evidence = true` (default), Python menjalankan enam tool
wajib pada snapshot yang sama sebelum menghubungi model: konteks tren 15m/1h/4h,
50 candle tertutup terakhir pada 15m, 20 candle pada 1h, 20 candle pada 4h,
indikator 15m dari 500 candle, dan maksimal lima keputusan simbol yang sama yang
tersedia pada cutoff. Tool ketujuh membawa bid, ask, mark, funding dan waktu
observasi yang dibekukan saat preflight. [Prompt scan](../src/bybit_agent/agent/prompts/entry_scan_v4.md)
meminta keputusan dalam satu respons. Tidak ada data akun dalam permintaan
tersebut; riwayat keputusan diperlakukan sebagai data tak tepercaya. Agent tetap
memutuskan LONG, SHORT atau WAIT
dan harus mengutip setiap ID tepat sekali, menyalin enam perbandingan EMA dan memakai ask untuk LONG atau bid untuk SHORT bila quote tersedia.
Koreksi dan batas waktu sama dengan analisis manual. Untuk memakai alur tool
calling manual pada kandidat, atur `TRADING_SCHEDULE__PREFETCH_EVIDENCE=false`.

Jika gateway secara eksplisit menolak parameter `response_format` dengan HTTP 400
saat mode JSON biasa, adapter mencoba sekali lagi tanpa parameter itu dalam
batas waktu yang sama. Validasi Pydantic tetap wajib. Mode native JSON Schema
tidak diturunkan. Di luar itu, kegagalan transien provider (timeout, koneksi,
429, atau HTTP 5xx) diulang terbatas oleh `agent/retry.py`: default satu retry
dengan jeda 1 detik (berlipat), hanya bila jeda masih muat dalam sisa anggaran
waktu pemanggil. HTTP 4xx lain dan error validasi tidak diulang.
Lihat [alur pemeringkatan](operasi-demo.md#opportunity-ranking-di-run-demo).

## Flow dan validasi analisis manual

1. Validasi konfigurasi LLM sebelum request exchange/model.
2. Bekukan candle, indikator, tren dan akun opsional dalam snapshot SQLite.
3. Agent menerima simbol, snapshot ID, cutoff dan batas tool calls.
4. Agent memilih lima tools read-only yang terikat ke snapshot. Wajib membaca
   konteks tren, candle 15m dan indikator 15m; panggilan lain opsional.
   Adapter meminta tool calling wajib untuk tools minimum yang belum dibaca dan
   menunda response_format JSON sampai bukti minimum tersedia, agar gateway tidak
   memprioritaskan JSON final sebelum tool use. Validasi akhir tetap berlaku bila
   provider mengabaikan permintaan tool calling atau memilih timeframe yang salah.
5. Agno mem-parsing output EntryDecision dan aplikasi memvalidasi ulang Pydantic,
   kelengkapan plan, geometri harga, required tools, serta evidence references.
   Jika schema, referensi bukti atau perbandingan EMA gagal setelah tools wajib tersedia,
   model mendapat satu kesempatan koreksi dengan schema dan hasil tools yang
   sama. Koreksi tetap menggunakan sisa timeout dan expiry awal. Tidak ada
   perbaikan deterministik harga/keputusan atau fallback otomatis ke WAIT.
6. Aplikasi menetapkan ID keputusan, simbol, model/prompt version, waktu hasil
   dan expiry. Model tidak boleh mengarang metadata tersebut.
7. Simpan hasil sukses ke jurnal keputusan dan finalisasi run secara atomik.

Keputusan berisi action LONG/SHORT/WAIT, thesis_summary, evidence_ids,
invalidation_description, entry_reference, stop_loss, take_profit, dan
max_holding_minutes. LONG/SHORT wajib memiliki level harga dan holding time;
WAIT wajib memiliki semua level dan holding time null.

EMA200 adalah konteks tren, bukan aturan pemaksa entry. Snapshot memakai candle
closed; tidak menyediakan executable quote/spread/fill. Level harga hasil agent
adalah usulan analisis, belum lolos sizing/risk engine atau kelayakan eksekusi.

## Validasi angka

Review posisi memakai enam bukti snapshot yang disiapkan aplikasi (tujuh bila
quote tersedia), tesis awal, VWAP aktual bila tersedia, SL/TP, `position_context`
(sisi, elapsed/remaining minutes, exit price dan unrealized percent pada quote),
serta tindakan, status tesis dan ringkasan alasan dari maksimal tiga review sukses sebelum cutoff. Batas respons per request
review adalah `analysis.max_review_output_tokens` dengan default 4096.
Satu koreksi berbagi timeout dan expiry awal. Penolakan review tidak menghentikan
polling proteksi. Setelah posisi ditutup, [refleksi](eksperimen-forward.md)
dapat dijalankan terpisah.

[entry_v3](../src/bybit_agent/agent/prompts/entry_v3.md) dan
[review_v5](../src/bybit_agent/agent/prompts/review_v5.md) meminta objek
`ema_checks` dan ID bukti dari `get_trend_context()`. [facts.py](../src/bybit_agent/agent/facts.py)
membandingkan close terakhir setiap timeframe dengan EMA20 dan EMA200 pada
timeframe tersebut sebelum pembulatan. Setiap nilai wajib cocok persis dengan
`above`, `below` atau `at`. Contoh keluaran parsial untuk close 660,36 dan EMA20 661,07
adalah `"m15_ema20": "below"`. Nilai yang keliru memicu `EMA_COMPARISON_MISMATCH`.

Model menjelaskan momentum, struktur dan invalidasi dengan kalimat kualitatif.
Validator menolak digit, simbol perbandingan dan nama indikator yang dilindungi
dalam narasi. Harga usulan dan durasi tetap berada di field terstruktur.
Engine menambahkan kalimat faktual 15m ke ringkasan sesudah validasi. Objek
`verified_facts` dalam audit dan hasil `analyze-once` menyertakan close, EMA,
RSI, ATR serta enam perbandingan. Format keputusan yang disimpan tetap kompatibel
dengan replay lama tanpa mengubah snapshot atau keputusan terdahulu.

Entry mendapat satu kesempatan koreksi pada snapshot yang sama. Jika tetap
keliru, tidak ada keputusan maupun order. Review yang gagal tidak dapat memicu
CLOSE dari agent. Proteksi dan batas waktu posisi tetap dikelola engine.
Pemeriksaan ini tidak menilai seluruh interpretasi kualitatif atau profitabilitas.

Default batas waktu 60 detik, 8 tool calls, max output tokens 5000, dan expiry
90 detik sejak cutoff snapshot. Runtime memakai timeout async dan menolak hasil
yang expired. Retry transien default satu kali dengan jeda 1 detik
(`analysis.max_provider_retries`, `analysis.provider_retry_delay_seconds`) dan
selalu memakai sisa anggaran yang sama. Satu koreksi schema/bukti/EMA diizinkan
dalam budget waktu yang sama; kegagalan kedua tetap ditolak.

`analysis.daily_token_budget` (default kosong) membatasi total token LLM per hari
UTC yang dilaporkan provider. Token dicatat di tabel `llm_usage`; saat batas
terlewati, alert `LLM_BUDGET_EXHAUSTED` dicatat dan alur LLM berikutnya
(analisis, review, ranking, refleksi, comparison) ditolak. Satu alur yang sedang
berjalan masih dapat melewati batas. Token yang tidak dilaporkan provider tidak
terhitung.

## Audit

SQLite schema versi 3 menambahkan `analysis_runs`; data candle dan snapshot
sebelumnya tetap dipertahankan. Run mencatat status RUNNING/SUCCEEDED/FAILED/
TIMEOUT, snapshot ID, prompt/config hash, versi package, model ID yang diminta,
tool results beserta evidence, durasi, dan token usage bila dilaporkan provider.
Biaya uang dan identitas model upstream yang dipilih gateway belum dihitung;
model ID yang diminta tidak selalu membuktikan provider upstream aktual.

Hasil gagal tidak berubah menjadi WAIT dan tidak dipublikasikan ke `decisions`.
Audit hanya menyimpan error code yang aman, tidak raw provider error,
API keys, full LLM conversation, atau chain-of-thought. Agno telemetry dimatikan.
Run yang terputus bisa tertinggal dalam status `RUNNING`. Perintah `recover` dan
scheduler menandai analisis yang melewati timeout awal ditambah 60 detik sebagai
`FAILED` dengan kode `INTERRUPTED`. Perintah `analyze-once` berhenti di jurnal
keputusan. Untuk mengikuti proses sampai order dan proteksi, lihat
[panduan pembukaan posisi Demo](entry-demo.md).

Tes protokol menggunakan Agno dan SDK OpenAI asli dengan HTTP mock untuk kedua
mode JSON, termasuk pemanggilan tools dan keputusan LONG/SHORT/WAIT. Keberhasilan
mock belum membuktikan dukungan fitur model yang dipilih pada OmniRoute aktual.

## Referensi

- [Agno structured output dengan tools](https://docs.agno.com/input-output/structured-output/agent)
- [OmniRoute OpenAI compatibility](https://omniroute.qjai.org/docs/reference/OPENAI_COMPATIBILITY)
