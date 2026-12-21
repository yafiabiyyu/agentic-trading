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

Model/rute harus mendukung function/tool calling. Default menggunakan JSON mode
dan validasi Pydantic lokal. Set `LLM_STRUCTURED_OUTPUTS=true` jika route/model
mendukung native JSON Schema beserta tool calling. Tidak ada fallback otomatis
ke provider lain di aplikasi; kemampuan fallback gateway mengikuti konfigurasimu.

## Menjalankan

```powershell
uv sync --locked
uv run bybit-agent analyze-once --config configs/demo.example.toml
# Opsional: sertakan snapshot kondisi akun Demo sebagai tool data untuk LLM.
uv run bybit-agent analyze-once --config configs/demo.example.toml --account
```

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

## Flow dan validasi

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

[entry_v3](../src/bybit_agent/agent/prompts/entry_v3.md) dan
[review_v2](../src/bybit_agent/agent/prompts/review_v2.md) meminta objek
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

Default batas waktu 60 detik, 8 tool calls, max output tokens 2500, dan expiry
90 detik sejak cutoff snapshot. Runtime memakai timeout async dan menolak hasil
yang expired. Jika data/provider lambat, periksa batas ini berdasarkan observasi;
tidak ada retry jaringan otomatis. Satu koreksi schema/bukti/EMA diizinkan dalam
budget waktu yang sama; kegagalan kedua tetap ditolak.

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
