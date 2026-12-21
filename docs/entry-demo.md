# Membuka dan memantau posisi ZEC di Bybit Demo

`run-demo` bisa membuka posisi LONG atau SHORT pada kontrak perpetual `ZEC/USDT:USDT`.
Agno mengusulkan arah, harga acuan, stop loss, take profit dan durasi. Python
memvalidasi angka, menghitung ukuran posisi dan leverage, lalu memutuskan apakah
order boleh dikirim. **Bukti posisi terbuka dengan SL dan TP terverifikasi adalah
status `PROTECTED`.** Posisi bisa sudah terisi sebelum mencapai status ini.

## Satu siklus dari PowerShell

Jalankan dari root project. Gunakan key akun Demo dengan izin membaca akun,
mengelola posisi dan membuat order. Simpan key di `.env` lokal sesuai
[contoh konfigurasi](../.env.example) dan [panduan OpenAI Like melalui OmniRoute](agent-analysis.md).

### 1. Cek akun dan pekerjaan yang masih aktif

```powershell
uv run --locked bybit-agent reconcile
uv run --locked bybit-agent preflight --symbol "ZEC/USDT:USDT"
```

- `IDLE` berarti jurnal lokal tidak memiliki transaksi yang masih dikelola bot.
  Periksa juga `positions` dan `orders` dari akun Demo.
- Untuk entry baru, cari `ready: true`, `cross: true`, `one_way: true` serta nol
  posisi dan order linear USDT. Jika `ready` bernilai `false`, lihat `reasons`.
- `demo_enabled: false` dapat muncul bersamaan dengan `ready: true`. Pemeriksaan
  ini hanya membaca akun dan harga. Izin tulis API key belum teruji.

### 2. Pilih analisis saja atau eksekusi Demo

Untuk melihat keputusan dan enam perbandingan EMA tanpa mengirim order, gunakan
perintah berikut. Langkah ini opsional.

```powershell
uv run --locked bybit-agent analyze-once --symbol "ZEC/USDT:USDT"
```

**Blok berikut mengizinkan perubahan leverage dan pengiriman order di Bybit Demo.**
Ia mengaktifkan eksekusi selama perintah berjalan lalu memulihkan nilai environment
PowerShell sebelumnya. File `.env` tetap sama.

```powershell
$sebelumnya = $env:TRADING_EXECUTION__DEMO_ENABLED
try {
    $env:TRADING_EXECUTION__DEMO_ENABLED = "true"
    uv run --locked bybit-agent run-demo --symbol "ZEC/USDT:USDT" --confirm-demo
} finally {
    $env:TRADING_EXECUTION__DEMO_ENABLED = $sebelumnya
}
```

`run-demo` melakukan analisis baru. Hasil `analyze-once` atau simulasi sebelumnya
tidak bisa dikirim sebagai order. Jika ada transaksi aktif di jurnal, bot
melanjutkan pemantauannya terlebih dahulu, termasuk bila simbolnya berbeda.

Tanpa `--continuous`, bot memproses satu penutupan candle 15m. Jika posisi terisi,
**biarkan terminal berjalan** untuk memantau proteksi, review dan batas durasi.
Satu siklus bisa berlangsung sampai posisi tertutup atau perlu pemulihan.
`schedule` dan `run-demo` berbagi penanda simbol dan waktu penutupan di SQLite.
Jika muncul `DUPLICATE`, tunggu penutupan 15m berikutnya. Penanda tetap berlaku
meski percobaan sebelumnya gagal.

## Dari keputusan ke order

```mermaid
flowchart TD
    A[run-demo] --> B{Ada transaksi aktif?}
    B -->|Ya| M[Pantau order dan posisi]
    B -->|Tidak| C[Cek candle dan kesiapan akun]
    C -->|Lolos| D[Snapshot 15m, 1h, 4h dan analisis Agno]
    C -->|Gagal| N[Tanpa entry baru]
    D --> E{Keputusan tervalidasi?}
    E -->|Gagal atau WAIT| N
    E -->|LONG atau SHORT| F[Periksa harga, risiko, ukuran dan leverage]
    F -->|Ditolak| N
    F -->|Lolos| G[Simpan intent dan verifikasi leverage]
    G -->|Gagal| N
    G -->|Lolos| H[Order market dengan SL dan TP]
    H --> M
    M -->|Posisi dan proteksi cocok| P[PROTECTED]
    M -->|Status tidak pasti| R[Rekonsiliasi]
    P -->|HOLD| M
    P -->|Posisi ditutup dan fill cocok| X[CLOSED dan hasil bersih]
```

| Tahap | Fungsi yang dijalankan | Syarat atau keluaran |
|---|---|---|
| Pemicu | [schedule dan cycle](../src/bybit_agent/scheduler.py) | Memakai waktu server, candle 15m tertutup dan satu klaim per simbol per penutupan. |
| Validasi | [validate_proposal](../src/bybit_agent/agent/analysis.py) | Wajib ada bukti dari tool tren, pembacaan candle dan indikator 15m, serta enam perbandingan EMA yang sesuai. |
| Pemeriksaan risiko | [assess dan size](../src/bybit_agent/risk/engine.py) | Menguji masa berlaku, kuotasi, spread, deviasi, risiko, margin dan batas instrumen. |
| Persiapan | [submit_entry](../src/bybit_agent/execution/engine.py) | Menyimpan rencana eksekusi atau *intent*. Bila leverage diubah, bot membaca ulang akun dan kuotasi. Perubahan leverage bisa menetap walau order dibatalkan sebelum dikirim. |
| Order | [DemoBroker.submit](../src/bybit_agent/exchange/demo.py) | LONG mengirim Buy dan SHORT mengirim Sell. Order market membawa SL dan TP mode Full dengan pemicu LastPrice. |
| Pemantauan | [monitor](../src/bybit_agent/execution/monitor.py) dan [inspect_order](../src/bybit_agent/execution/engine.py) | Mencocokkan status order, kuantitas, sisi posisi, riwayat eksekusi dan proteksi. |

[Bybit Demo](https://bybit-exchange.github.io/docs/v5/demo) mendukung pembuatan order
dan pengaturan leverage. [Respons penerimaan order](https://bybit-exchange.github.io/docs/v5/order/create-order)
bersifat asinkron. Bot ini memeriksa status selanjutnya melalui REST.

## Mengapa sinyal SHORT bisa berhenti sebelum order

[Perbandingan angka](../src/bybit_agent/agent/facts.py) memakai nilai sebelum pembulatan
untuk setiap timeframe. Contoh ZEC sebelumnya menghasilkan `660.36 < 661.07`,
sehingga `m15_ema20` wajib bernilai `below`. Agent mendapat satu kesempatan
memperbaiki kesalahan format, bukti atau perbandingan pada snapshot yang sama.
Bila tetap gagal, tidak ada keputusan. Lihat [validasi angka](agent-analysis.md#validasi-angka).

**Kasus ZEC pada 21 Desember 2026 pukul 12.15 WIB** menunjukkan tiga hasil berbeda.

| Tahap | Hasil |
|---|---|
| Siklus Demo | `INVALID_OUTPUT` setelah koreksi. Tidak ada keputusan, pemeriksaan ukuran posisi atau pengiriman order. |
| Analisis ulang pada salinan snapshot | `SHORT` dengan acuan 659.94, SL 666.58 dan TP 649.00. Keenam perbandingan EMA cocok. Data ini sudah kedaluwarsa untuk entry. |
| Simulasi jika bid sama dengan acuan | Ukuran 0.38 ZEC. Leverage kalkulator 99× dibatasi menjadi 75× berdasarkan aturan Bybit saat pengujian. Angka ini tidak diterapkan ke akun. |

Bot menggunakan **bid untuk SHORT** dan **ask untuk LONG**. Rumus deviasi adalah
`abs(harga / entry_reference - 1) × 100%`. Jika close 657.27 dipakai sebagai
pengganti bid dalam simulasi, deviasinya sekitar 0,405%, melampaui batas default
0,15%. Hasilnya `ENTRY_DEVIATION`. Bid aktual pada saat itu tidak tercatat.
Bot tidak memasang limit order untuk menunggu harga kembali ke acuan.

Default lain mencakup masa berlaku 90 detik sejak snapshot, usia kuotasi dan data
akun maksimal 5 detik, risiko 0,25% ekuitas, serta rasio imbalan terhadap risiko
neto minimal 1,2. Lihat [rumus dan batas ukuran posisi](operasi-demo.md#ukuran-posisi-dan-leverage).

## Membaca status saat bot berjalan

`status: SUCCEEDED` berarti analisis berhasil. Lihat juga `action`, lalu
`state` yang dicetak selama pemantauan atau `execution.state` pada hasil akhir.

| Status | Arti dan tindakan |
|---|---|
| `WAIT` | Agent memilih menunggu. Tidak ada rencana order. |
| `BLOCKED` atau `REJECTED` | Periksa `reason` atau `reasons` untuk kendala akun, risiko, leverage atau penolakan order. |
| `ACKNOWLEDGED` | Bybit menerima permintaan. Bot masih perlu memeriksa apakah order terisi. |
| `PARTIALLY_FILLED` atau `PROTECTION_PENDING` | Posisi bisa sudah terbuka. Pantau jumlah, SL dan TP. |
| `PROTECTED` | Bot membaca posisi dengan ukuran positif, sisi sesuai dan SL/TP yang cocok. |
| `CLOSING` atau `CLOSED` | Penutupan sedang berlangsung atau sudah terkonfirmasi. Saat `CLOSED`, `ledger` berisi harga rata-rata, biaya dan hasil bersih. |
| `UNKNOWN` atau `RECOVERY_REQUIRED` | Jangan kirim ulang order. Cocokkan jurnal dengan posisi dan riwayat di Bybit Demo. |

Selama pemantauan, agent meninjau posisi yang terproteksi pada penutupan 15m
berikutnya. Review valid dapat menghasilkan `HOLD` atau `CLOSE`. Jika proteksi
tidak terpasang sampai batas waktu, hilang, atau durasi maksimum tercapai, engine
mencoba menutup posisi secara *reduce-only*. Gangguan koneksi bisa menunda proses.

Jika terminal terhenti, jalankan `uv run --locked bybit-agent reconcile` untuk
membaca status. Saat ada transaksi aktif, bandingkan `position_size`, `stop` dan
`target` dengan akun Demo. Untuk melanjutkan pengelolaan dengan izin tulis, lihat
[pemulihan dan eksekusi Demo](operasi-demo.md#siklus-eksekusi-demo). Jangan hapus
jurnal untuk melewati pemeriksaan transaksi aktif.
