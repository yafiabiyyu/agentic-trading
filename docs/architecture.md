# Arsitektur MVP

Dokumen ini adalah rancangan target dan mencakup modul yang belum tersedia.
Untuk perilaku yang sudah berjalan beserta diagram Archify, gunakan
[flow implementasi saat ini](current-flows.md).

## Tujuan dan cakupan

Agent menentukan apakah akan LONG, SHORT, atau WAIT berdasarkan data melalui tools.
Saat posisi aktif, agent memilih HOLD atau CLOSE. pandas-ta hanya menghitung
indikator; tidak menghasilkan sinyal entry. Tidak ada filter strategi tersembunyi
yang menentukan arah sebelum agent menganalisis.

MVP menggunakan Bybit Demo USDT linear perpetual, satu simbol atau hasil scanner,
one-way position mode, cross margin, dan satu posisi maksimum. Dukungan mode
akun/margin wajib diverifikasi saat startup; kegagalan verifikasi memblokir entry.
Spot, hedge mode, posisi simultan, scalping, pyramiding, partial exit, dan perubahan
stop/target oleh agent berada di luar MVP. Stop dan target awal tetap aktif.

Python 3.12 dipilih karena persyaratan pandas-ta yang saat ini ditampilkan di PyPI.
Versi dependency harus dikunci setelah uji kompatibilitas di Windows; dokumen ini
belum menetapkan kombinasi versi yang telah diuji.

Package manager wajib uv dengan pyproject.toml dan uv.lock. Kontrak data dan
output agent memakai Pydantic v2; konfigurasi runtime memakai pydantic-settings
BaseSettings dengan validasi startup. Detail prioritas sumber ada pada dokumen
struktur project.

## Komponen

```mermaid
flowchart TD
    S[Scheduler candle 15m] --> O[Orchestrator]
    O --> M[Snapshot builder]
    M --> X[CCXT adapter]
    X --> B[Bybit public data / Demo private REST]
    M --> A[Agno decision agent]
    A --> T[Read-only tools]
    T --> I[pandas-ta indicator service]
    T --> R[Snapshot repository]
    A --> D[Validated decision schema]
    D --> G[Risk engine]
    G --> E[Execution state machine]
    E --> X
    P[Order / position reconciliation] --> X
    P --> E
    O --> J[SQLite journal]
    E --> J
    J --> V[Metrics + agent reflection]
```

Satu proses async dan satu database SQLite cukup untuk MVP. Lock per simbol
mencegah dua siklus keputusan atau eksekusi yang tumpang tindih. Rekonsiliasi
berjalan terpisah dari panggilan LLM agar timeout model tidak menghentikan
pemantauan order. Agent tidak menerima kredensial atau tool pengiriman order.

| Komponen | Tanggung jawab |
|---|---|
| Orchestrator | Menentukan event, membangun konteks, menjalankan agent, meneruskan hasil tervalidasi |
| Market service | Candle selesai, timestamp UTC, gap, freshness, harga dan spread |
| Indicator service | EMA, RSI, ATR, volume; warm-up dan nilai NaN diperiksa |
| Agent Agno | Mengumpulkan bukti, menyusun tesis, keputusan dan rencana harga |
| Risk engine | Ukuran posisi, batas risiko, validasi geometris dan kelayakan order |
| Execution engine | Idempotency, submit, konfirmasi fill, proteksi dan close |
| Reconciler | Mencocokkan order/posisi lokal dengan exchange dan memulihkan state |
| Journal/evaluation | Audit event, metrik numerik, review dan perbandingan versi |

## Integrasi Bybit Demo

- Gunakan API key yang dibuat dari akun Demo Trading, bukan key mainnet atau testnet.
- REST private: `https://api-demo.bybit.com`; public market data menggunakan
  endpoint public mainnet. Demo bukan testnet dan tidak menggunakan sandbox mode
  sebagai pengganti demo mode.
- Adapter CCXT mengaktifkan demo melalui `enable_demo_trading(True)` sebelum
  request pertama, lalu memeriksa routing URL aktual dari versi yang dikunci.
  Private authenticated requests harus hanya menuju host demo yang diizinkan.
- Bybit Demo mendukung private WebSocket, tetapi tidak mendukung WS Trade.
  MVP mengirim order melalui REST CCXT dan memakai polling REST untuk
  rekonsiliasi. Private WebSocket adalah peningkatan berikutnya; public stream
  tetap memakai host public mainnet. Jangan mengasumsikan semua URL sama.
- Respons create-order hanya acknowledgement, bukan bukti fill. MVP mengonfirmasi
  lewat order, executions, dan posisi pada REST, dengan memperhitungkan delay
  konsistensi. Saat menambah WebSocket, event tetap perlu deduplikasi/rekonsiliasi.
- `BTC/USDT:USDT` adalah simbol unified internal CCXT; `BTCUSDT` digunakan pada
  parameter native yang memerlukannya. Konversi hanya dilakukan di adapter.
- Periksa market aktif, linear contract, contractSize, tick size, step size,
  minimum quantity/notional, position mode, margin mode, dan leverage aktual.
- Akun demo dikhususkan untuk bot agar transaksi manual tidak bertabrakan.
  Posisi/order asing menyebabkan entry diblokir sampai direkonsiliasi.

## Flow keputusan entry

1. Startup: validasi konfigurasi demo, market, akun, database, dan state exchange.
2. Saat candle 15m selesai, tunggu buffer data lalu pastikan candle benar-benar
   closed berdasarkan waktu exchange. Satu event ID per simbol dan close time.
3. Ambil candle 15m/1h/4h, harga, spread, funding, saldo, posisi dan order.
   Candle semua timeframe harus memiliki close time <= decision cutoff.
4. Simpan snapshot immutable dengan ID, timestamps setiap sumber, dan hash.
   Nilai indikator dihitung dari snapshot tersebut, bukan harga masa depan.
5. Agent membaca ringkasan dan dapat meminta tools tambahan dari snapshot yang
   sama. Jika data wajib kurang, output WAIT; tidak mengarang nilai pengganti.
6. Agno mengembalikan output Pydantic. Validator memeriksa schema dan referensi
   evidence. Maksimal satu perbaikan schema; kegagalan berikutnya menjadi
   `ANALYSIS_FAILED` dan tidak menghasilkan order.
7. Risk engine memvalidasi rencana, menghitung quantity dan mencatat hasilnya.
   Penolakan tidak memicu loop agent untuk mencoba melewati batas.
8. Sebelum submit, refresh harga/account state. Jika rencana expired, harga
   melewati toleransi, atau posisi berubah, batalkan intent.
9. Execution engine mengirim entry demo dan menelusuri state sampai final.

Default eksperimen: timeout analisis 60 detik, maksimum 8 tool calls, masa berlaku
rencana 90 detik dari snapshot, maksimum umur quote saat submit 5 detik, dan
deviasi entry 0,15%. Nilai tersebut parameter operasional demo, bukan hasil optimasi.
Jika budget habis, skip entry. Re-evaluasi baru memakai event berikutnya.

## Tools agent

Kontrak implementasi awal dan batas argumen yang berlaku dijelaskan pada
[read-only-tools.md](read-only-tools.md). Implementasi memakai `get_indicators`
untuk hasil perhitungan yang sudah dibekukan, bukan menghitung ulang melalui LLM.
Nama tools di tabel berikut merupakan rancangan awal yang dapat diperluas.

| Tool | Output |
|---|---|
| get_candles(snapshot_id, timeframe, limit) | OHLCV closed dan source timestamps |
| calculate_indicators(snapshot_id, timeframe, specs) | Nilai/seri indikator, parameters, warm-up status |
| get_market_context(snapshot_id) | Bid/ask, spread, funding dan timestamps |
| get_account_state(snapshot_id) | Equity, posisi, order, exposure |
| get_recent_decisions(as_of, limit) | Keputusan terdahulu yang sudah tersedia pada cutoff |

Semua tool read-only, symbol/timeframe/indicator di-allowlist, hasil dibatasi,
dan setiap hasil memiliki evidence ID. Riwayat refleksi pasca-cutoff tidak boleh
masuk replay. Tool tidak menyediakan kode Python arbitrer.

## Kontrak keputusan

EntryDecision:

```text
decision_id, event_id, snapshot_id, created_at, valid_until
agent_version, prompt_version, model_id, schema_version
symbol, action: LONG | SHORT | WAIT
thesis_summary, evidence_ids[], invalidation_description
entry_reference, stop_loss, take_profit: Decimal | null
max_holding_until: UTC datetime | null
```

Untuk LONG/SHORT, level harga dan batas waktu wajib. WAIT tidak memiliki rencana
order. Long wajib stop < entry < target; short target < entry < stop. Agent tidak
menentukan quantity/leverage dan confidence tidak dipakai sebagai probabilitas.
Simpan ringkasan alasan dan bukti tools; tidak perlu menyimpan chain-of-thought.

PositionReview:

```text
decision_id, snapshot_id, position_id, original_decision_id
action: HOLD | CLOSE
thesis_status: VALID | INVALID | UNCERTAIN
reason_summary, evidence_ids[], created_at, valid_until
```

UNCERTAIN tidak otomatis berarti CLOSE. Agent harus memberikan keputusan eksplisit
beserta alasan; kondisi darurat operasional ditangani aturan sistem terpisah.

RiskVerdict menyimpan allowed, reason_codes, equity_reference, risk_budget,
quantity_contracts, notional, leverage, estimated_costs dan checked_at.
ExecutionIntent menyimpan decision_id, intent_id, client_order_id, quantity,
side, reduce_only, protective levels, expiry dan state_version.

## Risk engine

Default demo memakai risiko awal 0,25% ekuitas per trade, leverage mengikuti
[kalkulator dan tier Bybit](operasi-demo.md), exposure notional maksimal 50% ekuitas, satu posisi, dan loss limit
harian 1% dari equity awal hari UTC. Batas harian memperhitungkan realized net
PnL dan unrealized losses; blok entry dilatch sampai reset hari berikutnya.
Posisi yang ada tetap dikelola dan boleh ditutup.

Untuk kontrak linear USDT:

```text
risk_budget = equity * risk_fraction
loss_per_contract = abs(entry - stop) * contract_size + estimated_cost_per_contract
contracts = floor_to_step(risk_budget / loss_per_contract)
```

Estimated costs mencakup fee entry/exit dan asumsi slippage yang dikonfigurasi.
Periksa kembali risiko dan margin setelah pembulatan harga/quantity. Jangan
membulatkan quantity ke atas demi minimum order; tolak jika terlalu kecil.
Leverage tidak mengurangi risiko harga atau menjamin fill pada stop.
Funding dicatat dan dipertimbangkan pada exposure/horizon review.

Risk engine tidak memilih arah market. Ia memblokir data stale, angka nonfinite,
evidence hilang, rencana invalid/expired, posisi konflik, dan pelanggaran batas.

## Eksekusi dan pemulihan

```text
PLANNED → VALIDATED → SUBMITTING → ACKNOWLEDGED → PARTIALLY_FILLED / FILLED
             ↘ REJECTED          ↘ UNKNOWN          ↘ CANCELED / EXPIRED
FILLED / PARTIALLY_FILLED → PROTECTION_PENDING → PROTECTED → CLOSING → CLOSED
PROTECTION_PENDING → RECOVERY_REQUIRED
```

- MVP menggunakan market entry dengan toleransi deviasi sebelum submit, satu
  stop-loss dan satu take-profit untuk seluruh posisi. Toleransi pre-submit
  tidak menjamin harga fill. Catat slippage aktual.
- Simpan intent dan client order ID unik sebelum request. Gunakan padanan native
  `orderLinkId` melalui adapter. Timeout submit menjadi UNKNOWN: cari order/fill
  dengan ID tersebut; jangan langsung membuat order baru.
- Proteksi awal dikirim bersama entry jika jalur API/CCXT mendukung dan sudah
  diuji; verifikasi kembali proteksi terhadap quantity yang benar-benar terisi.
- Jika partial fill, kelola bagian terisi, batalkan sisa bila melewati deadline,
  dan rekonsiliasi kemungkinan fill yang datang bersamaan dengan pembatalan.
- Jika stop tidak terkonfirmasi dalam deadline 10 detik, blok entry dan lakukan
  emergency reduce-only close. Jika API tidak tersedia, retry terbatas dengan
  backoff, tandai RECOVERY_REQUIRED dan tampilkan alert; jangan mengklaim posisi
  sudah tertutup sebelum exchange mengonfirmasi.
- CLOSE selalu mengurangi posisi aktual, tidak boleh membuka posisi berlawanan.
- Saat restart, baca posisi/order/fill exchange lebih dulu; pulihkan order yang
  belum final, deduplikasi executions, lalu lanjutkan scheduler.

## Evaluasi posisi aktif

Pada close candle 15m, agent menerima tesis awal, snapshot terbaru, riwayat review,
dan posisi aktual. Agent memeriksa apakah bukti terbaru mendukung tesis atau
memenuhi invalidation; output HOLD/CLOSE melewati validator dan eksekusi yang sama.
Tidak boleh menggeser stop lebih jauh, menambah posisi, atau membalik arah di MVP.
Untuk reversal, tutup dulu; entry berikutnya hanya pada event analisis baru.

Order/fill dipoll tiap 2 detik ketika pending dan akun/posisi tiap 5 detik ketika
aktif, dengan rate limiter/backoff. Ini tidak memanggil LLM. Max holding time
dieksekusi kode, bukan bergantung pada agent mengingatnya. Timeout LLM membuat
posisi tetap memakai proteksi yang ada dan mencatat REVIEW_FAILED.

## Evaluasi kualitas agent

1. **Per keputusan:** validitas schema, evidence, freshness, durasi, token/cost,
   tool errors, risk rejection dan kepatuhan terhadap batas.
2. **Per trade:** realized PnL, fees, funding teratribusi, slippage, net PnL,
   net R terhadap risiko awal yang dibekukan, MAE/MFE bila sampling memadai,
   exit reason dan kepatuhan pada rencana.
3. **Per periode/versi:** expectancy dalam R, drawdown marked-to-market,
   win rate, profit factor, exposure, turnover, biaya LLM dan frekuensi WAIT.
   Metrik tanpa sampel memadai diberi label belum konklusif; pembagi nol menjadi N/A.
4. **Reflection agent:** sesudah trade selesai, buat ringkasan bukti, pelanggaran,
   dan hipotesis perbaikan. Pisahkan fakta terhitung dari opini. Hasil tidak
   otomatis mengubah prompt, risk limit, atau bobot model.
5. **Perbandingan:** bekukan prompt/model/config, lakukan chronological replay
   dan holdout/walk-forward dengan biaya serta model fill yang eksplisit.
   Bandingkan dengan baseline aturan sederhana dan versi agent sebelumnya pada
   data/event yang sama. Baseline hanya untuk evaluasi, bukan filter entry agent.

Replay historis bukan jaminan tanpa leakage dari pengetahuan model. Batasi tools
pada cutoff, simpan respons asli, dan bedakan replay tersimpan dari rerun LLM
yang bisa berbeda. Gunakan forward demo sebagai bukti tambahan; kualitas fill
demo tidak dianggap identik dengan live. Tidak ada promosi otomatis ke live.

## Penyimpanan dan observability

SQLite menggunakan migration dan transaksi. Tabel utama: market_snapshots,
agent_runs, tool_calls, decisions, risk_checks, execution_intents, orders,
executions, position_events, trades, account_snapshots, reflections dan run_configs.
Unique keys untuk event_id, client_order_id dan exchange execution_id.
Semua waktu UTC; harga/quantity tersimpan sebagai decimal string atau scaled
integer. Payload JSON berversi menyimpan snapshot dan keputusan.

Simpan prompt/config hash, model identifier, package lock hash dan provider request
ID bila tersedia. Logs menggunakan run_id/decision_id/order_id untuk korelasi,
tanpa API secret atau header autentikasi. Alert MVP berupa log terstruktur dan
status CLI yang menonjol untuk keadaan recovery, bukan integrasi chat eksternal.

## Sumber teknis

Diperiksa pada 17 Desember 2026. Perilaku adapter tetap perlu uji integrasi versi terkunci.

- [Agno structured output dan tools](https://docs.agno.com/input-output/structured-output/agent)
- [CCXT dan Bybit demo mode](https://docs.ccxt.com/docs/comparisons/ccxt-vs-bybit-api)
- [Bybit Demo: endpoint, fitur, public/private WebSocket](https://bybit-exchange.github.io/docs/v5/demo)
- [Bybit create order: acknowledgement asynchronous](https://bybit-exchange.github.io/docs/v5/order/create-order)
- [pandas-ta: Python requirement dan prerelease](https://pypi.org/project/pandas-ta/)
