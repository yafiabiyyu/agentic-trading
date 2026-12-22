# Operasi Bybit Cross, simulasi dan evaluasi

Untuk uji terjadwal dengan parameter yang dibekukan, baca
[panduan eksperimen dan refleksi](eksperimen-forward.md).

Semua perintah dijalankan dari root project. Tambahkan `--config configs/demo.example.toml`
bila ingin menggunakan file contoh. Tanpa flag itu, Settings memakai default, environment
dan `.env`. Pair default di kode adalah BTC, sedangkan contoh TOML memilih ZEC.
Semua harga contoh bersifat ilustratif.

Sebelum menjalankan versi baru, baca [prosedur migrasi, operasi dan pengamanan Demo](pengamanan-demo.md). Proses lama harus berhenti sebelum watchdog atau writer baru diberi izin.

## Ukuran posisi dan leverage

```powershell
uv run bybit-agent size --symbol "ZEC/USDT:USDT" --capital 1000 --risk-pct 0.25 --entry 600 --stop 594 --target 620
uv run bybit-agent preflight --symbol "ZEC/USDT:USDT"
```

`size` mengambil spesifikasi dan batas risiko publik. Input modal dalam USDT,
`--risk-pct 0.25` berarti 0,25%. Preview menganggap seluruh modal tersedia, bid,
ask dan mark sama dengan entry, tanpa posisi atau order. `preflight` membaca akun
Demo yang sebenarnya. Nilai `ready` menggambarkan pemeriksaan saat itu. Hak tulis
API, fill dan proteksi perlu diuji terpisah.

Perhitungan di [calculator.py](../src/bybit_agent/risk/calculator.py) mengikuti
[tab XBTUSD](https://antiliquidation.gitlab.io/#XbtUsd) dan urutan pembulatan
[kode kalkulator](https://antiliquidation.gitlab.io/assets/scripts/main.js).
Tab tersebut mengonversi BTC ke USD. Di sini modal sudah dalam USDT.
Hasil setiap langkah yang dibulatkan menjadi input langkah berikutnya.

```text
capital            = round(equity_USDT, 2)
reference_risk     = round(capital / 100 × risk_pct, 0)
reference_stop_pct = round(abs(entry_reference - stop_loss) / entry_reference × 100, 2)
reference_notional = round(reference_risk / reference_stop_pct × 100, 0)
reference_leverage = round(reference_notional / reference_risk, 0)
exchange_leverage  = floor_to_step(min(reference_leverage, instrument_max, tier_max))
```

Contoh di atas menghasilkan risiko acuan 3 USDT, jarak stop 1%, nilai posisi acuan
300 USDT dan leverage 100×. Jika Bybit mengizinkan maksimal 75×, engine memilih 75×.
Untuk jarak 2% dan maksimum 75×, hasil 50× dipakai penuh. Engine membaca
[min, max, step](https://bybit-exchange.github.io/docs/v5/market/instrument) dan
[tingkat batas risiko](https://bybit-exchange.github.io/docs/v5/market/risk-limit)
per instrumen. Konfigurasi lama `exchange.leverage` harus dihapus. Jika risiko
atau jarak stop dibulatkan ke nol, tidak ada hasil yang terdefinisi dan entry ditolak.

[Risk engine](../src/bybit_agent/risk/engine.py) mengubah nilai posisi menjadi jumlah
kontrak dengan membagi notional acuan dengan harga acuan dan contractSize. Selanjutnya
engine memilih jumlah yang memenuhi semua batas, membulatkan ke bawah mengikuti qtyStep,
dan menolak jumlah di bawah minimum. Batas risiko uang tetap memakai angka presisi
penuh. Dalam contoh ini anggarannya 2,50 USDT meskipun kalkulator menampilkan 3.
Ukuran akhir memperhitungkan potensi rugi ke stop, biaya, slippage, maksimum order
market, margin tersedia dan eksposur nominal. `effective_leverage` adalah rasio
notional akhir terhadap ekuitas. `estimated_margin` memakai pendekatan konservatif
dengan cadangan biaya dan [mark price](https://www.bybit.com/help-center/article/Initial-Margin-USDT-Contract).
Kalkulator tidak memprediksi harga likuidasi akun Cross.

Parameter awal eksperimen meliputi risiko 0,25% per posisi, eksposur nominal 50%
ekuitas, minimum reward/risk neto 1,2, spread 10 bps, fee 6 bps per sisi dan
slippage 3 bps per sisi. Sesuaikan asumsi biaya dengan akun. Batas rugi 1%
diukur dari ekuitas pertama yang tercatat pada hari UTC oleh jalur Demo. Pelanggaran
yang teramati saat cek entry atau pembacaan ekuitas posisi terproteksi
mengunci entry berikutnya sampai hari UTC baru.
Perpindahan saldo eksternal dapat memengaruhi angka ini. Gunakan akun Demo khusus.

## Streaming beberapa pair

Jalankan salah satu perintah berikut dari root project.

```powershell
uv run --locked bybit-agent scan --top 5
uv run --locked bybit-agent watch --top 5 --seconds 30
uv run --locked bybit-agent watch --top 5
uv run --locked bybit-agent watch --top 5 --analyze
```

| Perintah | Kapan bekerja | Hasil |
|---|---|---|
| `scan` | Sekali | Peringkat kandidat dan metrik pasar |
| `watch` | Terus sampai Ctrl+C atau batas `--seconds` | Harga beberapa pair sekaligus, tanpa LLM dan tanpa menulis SQLite |
| `watch --analyze` | Saat Bybit mengonfirmasi penutupan candle 15m sesudah langganan dimulai | Satu analisis Agno per simbol dan waktu penutupan, disimpan ke SQLite |
| `schedule --scan --continuous` | Langsung, kemudian setiap penutupan 15m | Pemindaian dan analisis berkala via REST |

Semua perintah di atas hanya membaca dari Bybit. Opsi `--analyze` menggunakan
kuota provider OpenAI Like. **Banyak pair yang dipantau tetap terpisah dari
batas satu posisi Demo.** Eksekusi hanya ada di jalur Demo dengan konfirmasi.

1. [Scanner](../src/bybit_agent/market/universe.py) menyaring perpetual linear USDT
   aktif berdasarkan turnover, rentang 24 jam dan spread. Kandidat diurutkan
   menurut jumlah peringkat ketiganya dengan bobot sama. Turnover serta rentang
   lebih besar dan spread lebih kecil mendapat peringkat lebih baik. Saat seri,
   spread terkecil lalu nama simbol menentukan urutan. Jumlah kandidat bisa
   kurang dari `--top`. Default `exclude_bases = ["BTC", "ETH", "SOL"]` berlaku
   untuk seluruh scan otomatis. Isi `[]` untuk menyertakan semua aset dasar.
   Pilihan manual dengan `--symbol` tetap tersedia.
2. [Pemantau](../src/bybit_agent/watch.py) memakai tiga kandidat secara default.
   Gunakan `--top 1` sampai `--top 10`. Bagian `[schedule]` di
   [TOML](../configs/demo.example.toml) mengatur `candidates`,
   `rescan_seconds` (300) dan `display_seconds` (5). Pemindaian ulang yang
   berhasil memperbarui langganan. Kandidat yang keluar juga dikeluarkan dari
   antrean analisis yang belum dimulai. Jika pemindaian gagal sementara, bot
   mempertahankan daftar sebelumnya dan menampilkan `SCAN_FAILED`.
3. Satu [WebSocket publik](../src/bybit_agent/exchange/public_stream.py) menerima
   [kline 15m](https://bybit-exchange.github.io/docs/v5/websocket/public/kline)
   untuk semua kandidat. Harga `LAST` dan perubahan `15M` terhadap pembukaan
   candle dapat berubah sampai penutupan. `UTC` menunjukkan waktu pesan Bybit.
   `PENDING` berarti menunggu data, `LIVE` berarti data diterima, dan `STALE`
   berarti tidak ada pembaruan selama lebih dari 90 detik. Gunakan `--json`
   untuk data terstruktur. Output yang dialihkan ke file otomatis memakai JSON.
4. Saat koneksi terputus, bot menampilkan `RECONNECTING`, menyambung kembali
   dan mendaftarkan ulang semua topik. Koneksi mengikuti
   [panduan Bybit](https://bybit-exchange.github.io/docs/v5/ws/connect).
   Bot tidak menjalankan analisis retrospektif bila konfirmasi penutupan terlewat.
5. Hanya `--analyze` yang memasukkan `CANDLE_CLOSED` ke antrean. Setelah buffer
   lima detik, bot memeriksa ulang candle terakhir via REST dan mengambil 500
   candle tertutup per timeframe 15m, 1h dan 4h. Ketidaksesuaian waktu ditandai
   `MISSED`. Agno bekerja bergiliran agar permintaan model tidak menumpuk.
   Harga semua kandidat tetap diperbarui saat model memproses satu pair.

**Gunakan `watch` tanpa `--analyze` untuk mendampingi `run-demo`.**
`watch --analyze`, `schedule` dan `run-demo` berbagi kunci simbol dan waktu
penutupan di database yang sama. Jika dijalankan bersamaan, proses pertama
memproses candle dan proses berikutnya menerima `DUPLICATE`.

Jika Windows mengunci `bybit-agent.exe` karena proses lama masih berjalan,
gunakan `uv run --locked --isolated bybit-agent watch --top 5` di terminal lain.
Opsi `--isolated` memisahkan lingkungan Python. Path database tetap mengikuti
konfigurasi. Untuk memperbarui lingkungan utama setelah proses lama berhenti,
jalankan `uv sync --locked`.

## Opportunity Ranking di run-demo

Uji alur lengkap dengan akses baca akun Bybit Demo dan model yang dikonfigurasi.

```powershell
uv run --locked bybit-agent run-demo --scan --top 3 --dry-run
uv run --locked bybit-agent history --limit 10
```

1. Scanner menentukan daftar kandidat. Setiap pair melewati preflight Cross
   dan One-Way, lalu bot mengambil snapshot dari candle 15m terakhir yang sudah
   ditutup serta konteks 1h dan 4h. Akses REST bergiliran. Analisis model
   dapat berjalan bersamaan hingga `schedule.analysis_concurrency` (default 3).
2. Agent menilai tiap kandidat. Hanya rencana LONG atau SHORT yang valid, masih
   berlaku, dan lolos pemeriksaan harga, sizing dan risiko yang bisa dipilih.
   Periksa `stage`, `error_code` dan `reasons` per pair jika hasil kelompok
   menunjukkan `NO_ELIGIBLE_CANDIDATES`. Kegagalan analisis dibedakan dari WAIT.
3. Jika hanya satu rencana lolos, hasilnya `ONLY_ELIGIBLE_CANDIDATE`. Jika ada
   beberapa, [ranker](../src/bybit_agent/agent/ranking.py) membandingkan tren,
   momentum, jarak stop dan target terhadap ATR, reward/risk neto, biaya,
   deviasi harga, spread serta likuiditas. Model mengurutkan semua simbol
   dan memilih SELECT atau WAIT. Output tidak valid mendapat satu koreksi dengan
   kandidat yang sama; bila tetap tidak valid atau melewati batas waktu
   `schedule.ranking_timeout_seconds`, entry dihentikan.
4. `--dry-run` memakai kuota model dan menyimpan snapshot, keputusan dan event
   `preview` serta `ranking_preview` di SQLite. Mode ini tidak membuat order,
   mengubah leverage, memperbarui batas harian atau memakai jatah eksekusi candle.
   `SELECTED` hanya menunjukkan pilihan. Periksa `execution.state` untuk eksekusi.

Jika eksekusi Demo diaktifkan, perintah berikut **dapat membuka posisi Demo**.

```powershell
uv run --locked bybit-agent run-demo --scan --top 3 --confirm-demo --continuous
```

Bot memeriksa ulang penutupan candle, harga, akun dan risiko sebelum entry.
Maksimal satu pair dipilih per penutupan 15m. Jika pilihan ditolak atau kedaluwarsa,
bot tidak beralih ke peringkat kedua. Proses yang dimulai ulang pada penutupan yang
sama dapat menghasilkan `DUPLICATE`.

## Memeriksa riwayat siklus

```powershell
uv run --locked bybit-agent history --limit 20
uv run --locked bybit-agent history --symbol "ETH/USDT:USDT" --limit 5
```

`history` hanya membaca tabel `events` di SQLite. Hasil diurutkan dari candle
terbaru dalam UTC. Periksa `action` untuk keputusan dan `execution.state` serta
`execution.reasons` untuk hasil jalur Demo. Sebuah analisis bisa `SUCCEEDED`
walau entry `REJECTED`. Riwayat ini tidak mencakup `analyze-once` manual.

Event baru yang gagal mencatat `stage` dan `error_type`. Validasi data dapat
menampilkan nama skema, field dan jenis kesalahan. Kegagalan Agno yang sudah
memiliki jurnal mencantumkan `run_id` dan `error_code`. Misalnya,
`PROVIDER_RUN_INCOMPLETE` berarti model tidak menyelesaikan analisis meski
harga pasar mungkin tetap diperbarui. Jika tersedia, `provider_http_codes` dan
`provider_failure` menunjukkan jenis kegagalan seperti `RATE_LIMIT`,
`GATEWAY_TIMEOUT` atau `CONNECTION`. `ANALYSIS_TIMEOUT` berarti waktu analisis
lokal habis. `analysis_seconds` dan `provider_request_count` membantu membedakan
respons pertama yang lambat dari beberapa panggilan model. Uji rute secara
terpisah dengan `uv run --locked bybit-agent diagnose --llm`.
Event lama tetap memiliki detail aslinya.

Untuk `InvalidNonce` saat GET privat, pembaca menyinkronkan selisih waktu klien
CCXT ke server Bybit lalu menandatangani ulang permintaan baca paling banyak
sekali dalam anggaran retry. `clock_resyncs` mencatat sinkronisasi yang terjadi.
Jam sistem dan jendela waktu penerimaan tidak diubah. Jika berulang, periksa
sinkronisasi jam Windows, latensi dan [aturan timestamp Bybit](https://bybit-exchange.github.io/docs/v5/guide).

Saat GET menerima HTTP 429 atau kode Bybit 10006, pembaca dapat mencoba kembali
maksimal dua kali dengan jeda satu dan dua detik. Bot memperhitungkan jeda dari
server dan melewatkan percobaan cepat bila perlu menunggu lebih dari lima detik.
HTTP 403 menghentikan percobaan otomatis. Periksa [kode error](https://bybit-exchange.github.io/docs/v5/error)
dan [batas akses Bybit](https://bybit-exchange.github.io/docs/v5/rate-limit).
`read_retries` menunjukkan jumlah percobaan ulang. Mekanisme ini tidak mengulang
perintah order, perubahan leverage atau polling broker untuk posisi aktif.

## Scan, jadwal dan simulasi

```powershell
uv run bybit-agent scan
uv run bybit-agent schedule --symbol "ZEC/USDT:USDT" --paper
uv run bybit-agent schedule --scan --paper --continuous
uv run bybit-agent evaluate
uv run bybit-agent evaluate --offline
uv run bybit-agent report
uv run bybit-agent recover
```

- `scan` membaca ticker publik untuk perpetual USDT aktif. Filter awal memakai turnover
  24 jam minimal 10 juta USDT, rentang high/low minimal 1% dan batas spread.
  Default tiga kandidat, maksimum sepuluh.
  Tidak ada panggilan LLM sampai perintah analisis dijalankan.
- `schedule` memproses penutupan 15m terakhir. Buffer default 5 detik. Flag
  `--continuous` menjalankan loop di terminal hingga dihentikan. Setiap pasangan
  simbol dan waktu penutupan diproses maksimal sekali dalam satu database, termasuk
  saat gagal. `schedule` dan `run-demo` berbagi penanda ini. `analyze-once` tetap
  merupakan perintah manual terpisah. Candle yang terlewat selama program mati
  tidak memicu entry retrospektif.
- `--paper` memperbarui simulasi setelah siklus analisis. `evaluate` juga bisa
  dijalankan sendiri. Keputusan tersimpan diurutkan berdasarkan waktu publikasi
  dan ID. Agent tidak dipanggil ulang. Menambahkan `--symbol` pada `evaluate` dan
  `report` membuat eksperimen terpisah untuk satu pair. Gunakan filter dan
  konfigurasi yang sama untuk keduanya.
- `recover` menandai run analisis yang melewati timeout aslinya ditambah 60 detik
  sebagai gagal. Event lama tetap terkunci. Rekonsiliasi order punya jalur tersendiri.

### Menghentikan mode continuous

Tekan **Ctrl+C** sekali di terminal. `schedule --continuous` dan
`run-demo --continuous` menampilkan `STOPPED` dengan alasan `CTRL_C` dan keluar
dengan kode 0. Bila bot sedang menunggu candle, hasil siklus terakhir tetap sama.
Jika satu siklus sedang diproses, jurnal menandainya `INTERRUPTED`. Bot tetap
mencegah entry ulang untuk simbol dan penutupan candle yang sama.

**Ctrl+C menghentikan pemantauan lokal.** Bot tidak mengirim permintaan penutupan
posisi atau pembatalan order saat dihentikan. Order yang sudah terkirim bisa
tetap terisi. Untuk mengecek transaksi Demo yang masih aktif, jalankan
`uv run bybit-agent reconcile`. Gunakan konfigurasi database yang sama.
Lihat [langkah pemulihan](#siklus-eksekusi-demo) untuk melanjutkan pemantauan.

Simulasi memakai pembukaan menit penuh berikutnya setelah publikasi dan hanya
menilai candle 1m yang sudah tertutup. Data 1m dan aturan instrumen tersimpan
di `evaluation_inputs`. Angka historis menggunakan spesifikasi yang tersedia
ketika evaluasi pertama dilakukan. Replay offline memakai salinan lokal dan
memerlukan evaluasi online sebelumnya. Tidak ada spread historis dari OHLC.
Posisi berakhir paling lambat pada menit penuh terakhir sebelum batas holding.
Jika terjadi gap melalui stop, harga pembukaan dipakai. Jika TP dan SL tersentuh
dalam satu menit tanpa urutan yang bisa ditentukan, SL didahulukan dan hasil
ditandai `ambiguous`. Fee dihitung pada dua sisi dan slippage masuk harga fill.
Funding memakai asumsi proporsional per delapan jam, default nol.

`signal_exit` mengukur sentuhan level usulan, termasuk sinyal yang ditolak. Portofolio
paper hanya membuka satu posisi sekaligus, memeriksa expiry, deviasi dan batas risiko.
`PENDING` atau `OPEN` berarti data berikutnya masih diperlukan. `WAIT` diamati
selama 60 menit secara default, tanpa transaksi. Laporan menampilkan net PnL,
expectancy R, win rate, profit factor, kurva ekuitas dan drawdown berdasarkan posisi
tertutup. Perbandingan arah dengan EMA200 menggunakan return horizon yang sama
tanpa biaya atau SL/TP. Statistik per versi mengelompokkan hasil portofolio
berdasarkan model, hash prompt dan konfigurasi. Sampel sedikit belum cukup
untuk menilai performa. Nilai tanpa pembagi yang valid ditampilkan sebagai null.

## Siklus eksekusi Demo

Untuk satu siklus ZEC, ikuti [panduan pembukaan posisi](entry-demo.md).
Panduan tersebut memuat aktivasi sementara di PowerShell, contoh deviasi harga
dan cara mengenali posisi dengan SL dan TP yang sudah terverifikasi.

`diagnose`, `snapshot`, `size`, `preflight`, `analyze-once`, `schedule`, `scan`, `watch`, `history`,
`evaluate`, `report`, `recover` dan `reconcile` tanpa konfirmasi tidak mengirim order.
Untuk mengaktifkan penulisan Demo gunakan `TRADING_EXECUTION__DEMO_ENABLED=true`
di environment atau `[execution] demo_enabled = true` dalam TOML yang dipilih,
lalu jalankan perintah dengan `--confirm-demo`.

```powershell
uv run bybit-agent run-demo --symbol "ZEC/USDT:USDT" --confirm-demo
uv run bybit-agent reconcile
uv run bybit-agent reconcile --confirm-demo
```

`run-demo` memeriksa intent lama terlebih dahulu. Untuk entry baru, akun harus
Cross (`REGULAR_MARGIN`) dan one-way, tanpa posisi atau order USDT linear lain.
Engine menyimpan intent, lalu [mengatur leverage](https://bybit-exchange.github.io/docs/v5/position/leverage)
buy dan sell yang sama bila perlu. Sesudah perubahan, engine membaca ulang akun
dan harga. Jika verifikasi gagal, tidak ada submit. Leverage yang berhasil diubah
tetap berlaku pada akun meskipun entry berikutnya ditolak.

Order market mengikutkan SL dan TP Full dengan trigger LastPrice. Engine
[memeriksa order](https://bybit-exchange.github.io/docs/v5/order/create-order),
[fill](https://bybit-exchange.github.io/docs/v5/order/execution) dan posisi lewat REST.
Hanya host [Demo](https://bybit-exchange.github.io/docs/v5/demo) menerima request
private. Polling tetap berjalan saat agent menilai HOLD/CLOSE. Ketika proteksi
hilang atau batas waktu posisi tercapai, engine mencoba close reduce-only pada
jumlah yang terverifikasi. Kegagalan exchange dapat menunda penutupan.

Setelah restart, `reconcile` menampilkan status lokal dan exchange. Versi dengan
konfirmasi melanjutkan pemantauan dan dapat membatalkan sisa entry atau menutup
posisi. Saat `RECOVERY_REQUIRED` bertahan, cek order, fill dan posisi di akun Demo.
Jangan menghapus jurnal atau mengulang entry untuk mengatasi hasil submit yang
belum jelas. Posisi asing atau histori yang tidak lengkap memerlukan pemeriksaan
manual. Proses harus tetap berjalan untuk review serta batas waktu otomatis.
