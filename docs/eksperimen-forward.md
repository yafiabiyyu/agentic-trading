# Eksperimen holdout dan forward

Tujuan eksperimen adalah mengukur kualitas keputusan pada periode yang ditetapkan
sebelum data tersedia. Satu eksperimen mencatat satu mode, satu konfigurasi dan
dua jendela waktu berurutan. Holdout merupakan periode pengamatan pertama.
Forward merupakan periode berikutnya dengan aturan yang sama. Jika ingin mengubah
aturan, daftarkan eksperimen baru dengan nama berbeda.

## Uji awal tanpa order

Jalankan dari root project dengan kredensial baca Demo dan LLM di `.env`.

```powershell
uv sync --locked
uv run --locked bybit-agent diagnose --llm
uv run --locked bybit-agent run-demo --scan --dry-run
uv run --locked bybit-agent history --limit 12
```

Periksa `selected_symbol`, `sizing`, serta `reasons` per pair. Pemilihan pair dapat
berakhir dengan WAIT atau penolakan risiko. Ketika semua kandidat gagal, baca
`stage`, `error_code` dan `run_id` masing-masing. Detail ada di
[panduan agent](panduan-agent.md).

## Mendaftarkan eksperimen

Contoh berikut memakai 60 hari holdout dan 60 hari forward, dengan target minimal
100 trade tertutup **per periode**. Pilih angka sebelum mendaftarkan eksperimen.
Parameter durasi dan sampel wajib diberikan. Nilai di contoh hanya ilustrasi.

```powershell
uv run --locked bybit-agent experiment-init --name preview-01 --mode preview --holdout-days 60 --forward-days 60 --min-trades 100 --horizon-minutes 60 --trials 1 --min-effect-bps 0
uv run --locked bybit-agent run-demo --scan --dry-run --experiment preview-01 --continuous
```

- Pendaftaran menyimpan parameter ke SQLite dan memulai jendela pada penutupan
  15m berikutnya. Proses pengamatan berjalan ketika perintah kedua aktif.
- Waktu menggunakan UTC dalam milidetik. Periode pertama mencakup
  `start_ms <= close_ms < forward_ms`. Periode kedua berakhir sebelum `end_ms`.
  Event yang terlewat tidak diputar ulang untuk membuka posisi.
- Nama eksperimen unik dalam satu database. Bot memeriksa hash kode Python,
  prompt, lockfile bila tersedia, model, gateway dan parameter efektif sebelum
  memulai siklus baru. Kredensial tetap lokal. Gunakan konfigurasi dan database
  yang sama setiap kali melanjutkan. Jika memilih TOML, berikan `--config` pada
  setiap perintah. Tetapkan jumlah kandidat lewat `schedule.candidates` sebelum
  pendaftaran. Override `--top` yang berbeda akan ditolak.
- Preview memakai GET akun Demo, menyimpan event, memanggil LLM dan memakai
  kuota provider. Preview tidak mengatur leverage atau mengirim order.
- Dalam satu database, preview lain pada candle yang sama dapat mendahului
  eksperimen dan memicu `DUPLICATE`. Untuk jalur tulis, hindari menjalankan
  `watch --analyze` atau `schedule` bersamaan dengan eksperimen karena klaim
  entry dibagi per simbol dan candle. `watch` tanpa analisis hanya memantau harga.
- Saat periode berakhir, scheduler menghentikan entry baru. Pemantauan posisi
  aktif didahulukan sampai status terminal atau perlu rekonsiliasi. Proses
  membutuhkan terminal aktif. Ctrl+C menghentikan pemantauan lokal.

## Mode Demo yang dapat membuka posisi

Gunakan nama baru dan mode `demo`. Perintah kedua **dapat mengubah leverage dan
membuka posisi di akun Bybit Demo** jika `TRADING_EXECUTION__DEMO_ENABLED=true`.
Menambahkan `--continuous` menjalankan siklus berulang sampai periode selesai.

```powershell
uv run --locked bybit-agent experiment-init --name demo-01 --mode demo --holdout-days 60 --forward-days 60 --min-trades 100 --horizon-minutes 60 --trials 1 --min-effect-bps 0
uv run --locked bybit-agent run-demo --scan --confirm-demo --experiment demo-01 --continuous
```

Jika proses terhenti, periksa `uv run --locked bybit-agent reconcile`. Saat ada
intent aktif, lihat [panduan rekonsiliasi](operasi-demo.md#siklus-eksekusi-demo).
Pastikan hanya satu proses yang mengelola akun dan database ini.

## Membaca laporan

```powershell
uv run --locked bybit-agent experiment-report --name preview-01 --refresh
uv run --locked bybit-agent experiment-report --name preview-01
uv run --locked bybit-agent report
```

`--refresh` mengisi cache candle publik 1m tertutup dan spesifikasi instrumen.
Tanpa flag itu, laporan menggunakan data lokal. Simpan output JSON jika ingin
mengarsipkan kondisi laporan pada suatu waktu. `report` umum merangkum jurnal
lintas siklus, termasuk keputusan manual dan preview. Gunakan `experiment-report`
untuk menyaring hanya event dengan nama dan mode terdaftar.

| Bagian | Cara membaca |
|---|---|
| `cycles`, `candidate_status`, `failures` | Jumlah hasil batch, hasil per pair dan kode error. Satu batch dapat berisi beberapa kegagalan. |
| `quality` | Rasio keputusan valid, frekuensi WAIT, durasi persentil 95 dan penolakan per pemeriksaan risiko. Satu keputusan bisa diperiksa beberapa kali. |
| `paper_selected` | Hanya pemenang ranking, mulai pada open menit penuh setelah pemilihan. Ekuitas simulasi dimulai ulang per periode. |
| `paired_signals` | Arah agent dan EMA200 pada seluruh proposal valid dengan data lengkap. Horizon tetap 60 menit untuk setiap pasangan hasil. |
| `demo` | Intent dan ledger transaksi Demo yang benar-benar diterima jurnal. Periode ditentukan oleh candle keputusan awal, termasuk bila posisi selesai kemudian. |
| `coverage_gaps` | Data belum tersedia, periode observasi belum lengkap atau horizon melewati batas jendela. |
| `assessment` | `INCONCLUSIVE` bila bukti kurang. `READY_FOR_REVIEW` berarti sampel dapat diperiksa manual. Kedua status tidak mengaktifkan trading live. |

Untuk pembanding EMA200, close 15m di atas EMA200 berarti LONG, di bawah berarti
SHORT, dan sama berarti WAIT. WAIT bernilai nol dalam pembanding. Semua arah
dinilai pada harga awal dan akhir yang sama untuk setiap keputusan. Perbandingan
ini memakai persentase setelah fee, slippage dan asumsi funding, tanpa SL/TP atau
sizing. Simulasi portofolio menerapkan batas satu posisi, expiry, SL/TP, sizing
dan biaya tersendiri. Rencana dengan batas holding melintasi akhir periode
dikeluarkan dari simulasi periode tersebut. Perbandingan arah memerlukan horizon
yang sepenuhnya berada dalam jendela. Jangan menjumlahkan return arah yang
overlap menjadi hasil portofolio.

## Kriteria sampel dan ketidakpastian

Manifest baru membekukan horizon, jumlah percobaan, ambang efek, seed, ukuran blok, replikasi dan kriteria penilaian. Parameter `--trials` menyatakan jumlah variasi strategi yang diuji dalam satu keluarga. Tetapkan sebelum melihat hasil. Parameter `--min-effect-bps` adalah selisih minimal dalam basis poin. Angka contoh hanya titik awal.

- Snapshot scan dan review selalu memerlukan enam bukti dasar (tujuh bila quote tersedia): trend, candle 15m/1h/4h, indikator 15m, riwayat keputusan, dan quote. Kontrak tiga bukti tetap didukung pada analisis manual di luar eksperimen. Metadata instrumen yang dipakai saat keputusan dibekukan ikut digunakan saat replay eksperimen. Metadata yang hilang membatalkan penilaian atas sampel terkait. Replay manual lama dapat memakai metadata saat refresh dengan label `refresh_time`.
- Event menentukan keanggotaan periode. Harga awal berasal dari menit penuh pertama setelah publikasi keputusan atau setelah `selected_at` untuk pemenang. Seleksi wajib sesudah publikasi, sebelum expiry dan masih dalam candle yang sama. `paper_selected` adalah simulasi hipotetis pemenang termasuk bila eksekusi kemudian gagal. `failed_after_selection` memisahkan kegagalan tersebut. Hasil aktual memakai ledger. Ledger yang melintasi batas periode dikeluarkan dan dilaporkan.
- Tiap periode memiliki ekuitas simulasi awal sendiri. Jangan menafsirkan dua hasil sebagai kurva modal berkelanjutan. `paired_signals` memuat semua proposal valid termasuk WAIT dan sinyal yang diblokir risk engine. `selected_signals` dan `regimes_exploratory` adalah irisan deskriptif.
- [Inferensi berpasangan](../src/bybit_agent/evaluation/inference.py) mengelompokkan semua simbol per hari UTC. Sebanyak 10.000 replikasi bootstrap melingkar mengambil blok dua hari berurutan. Statistik utama adalah selisih rata-rata return arah bersih dalam poin persentase terhadap EMA200 dan strategi flat. Pengujian dua sisi memakai distribusi bootstrap yang dipusatkan. Koreksi Bonferroni membagi alfa 5% dengan empat pengujian dikalikan jumlah variasi terdaftar. Interval persentil yang disesuaikan harus seluruhnya di atas ambang dan p yang disesuaikan di bawah 5%. Variasi nol tidak lolos.
- Per periode diperlukan minimal 30 hari berisi observasi, setidaknya `max(100, min_trades)` transaksi tertutup, cakupan siklus dan keputusan valid masing-masing minimal 90%, serta net portofolio positif. `raw_slot_coverage` mencakup semua slot. `slot_coverage` mengecualikan slot tanpa scan yang terbukti ditempati posisi Demo tertutup. Kegagalan, integritas versi, ledger, proteksi dan cakupan model pembanding juga diperiksa.
- Ambang ini merupakan filter awal. Ukuran blok dua hari bisa terlalu pendek pada pasar dengan dependensi yang lebih lama. Jumlah trade tidak mewakili jumlah observasi independen. Tentukan kebutuhan sampel berdasarkan efek yang layak, variansi dan korelasi sebelum eksperimen. Hindari memilih hasil terbaik dari banyak horizon. Pengujian arah tidak membuktikan bahwa ranking, sizing, eksekusi dan review memberikan keuntungan. Jangan mengaktifkan trading live berdasarkan status laporan.

## Versi pembanding dan biaya LLM

Untuk membandingkan model sebelumnya, tambahkan `--previous-model "ID_MODEL_LAMA"`
saat `experiment-init`. Model itu harus dapat dipanggil melalui gateway yang sama.
Kemudian jalankan contoh berikut dengan nama eksperimen yang sudah terdaftar.

```powershell
uv run --locked bybit-agent experiment-report --name preview-01 --refresh --compare-previous 3
```

Opsi ini meminta maksimal tiga analisis baru dari model lama, menggunakan prompt
scan dan bukti awal yang sama. Data hasil trade tidak dikirim. Hasil pertama,
termasuk kegagalan, disimpan terpisah dari jurnal keputusan dan tidak dapat
memicu entry. Model pembanding mendapat maksimal satu koreksi dengan bukti yang sama. Kuota berlaku total per perintah dan diarahkan ke periode yang memiliki lebih sedikit hasil perbandingan.
Bandingkan `matched_agent_mean_pct` dan `previous_mean_pct` hanya pada pasangan
yang valid. Ini pengujian retrospektif model lama dan tidak merekonstruksi
pengetahuan historis atau gateway masa lalu. Tanpa ID model lama, hanya EMA200
yang tersedia sebagai pembanding berpasangan.

Isi `[pricing]` dalam TOML dengan `input_usd_per_million` dan
`output_usd_per_million` menurut tarif aktual provider. Jika tarif atau token
tidak tersedia, biaya dapat bernilai null. `complete=false` berarti cakupan
biaya tidak lengkap. Biaya per analisis, ranking dan review dicatat terpisah.
Perbandingan model lama, probe, dan refleksi opsional berada di luar total itu.

## Evaluasi posisi yang sudah ditutup

```powershell
uv run --locked bybit-agent report
uv run --locked bybit-agent reflect --intent-id "ID_INTENT"
uv run --locked bybit-agent reflect --intent-id "ID_INTENT" --llm
```

Ambil ID dari `demo` pada laporan umum. Fakta dihitung dari ledger, transisi
intent, review dan sampel posisi. Opsi `--llm` menyimpan opini, keterbatasan
dan hipotesis terpisah. Permintaan ulang memakai refleksi yang tersimpan.
Refleksi tidak mengubah prompt, risiko, parameter atau order.

Ledger menggabungkan partial fill berdasarkan ID eksekusi, menghitung VWAP,
biaya, funding dan net R terhadap risiko awal proporsional. Slippage masuk
dibandingkan dengan bid atau ask sebelum submit. Slippage keluar dihitung
terhadap level pemicu bila exit berasal dari SL/TP. Nilai positif berarti
harga lebih buruk. MAE dan MFE memakai sampel mark selama posisi terproteksi.
Drawdown memakai sampel ekuitas sekitar setiap 30 detik serta ekuitas entry
dan hasil neto. Sampel bisa melewatkan ekstrem di antara dua pembacaan.

Kontrak data exchange mengacu pada [ticker Bybit](https://bybit-exchange.github.io/docs/v5/market/tickers)
dan [riwayat eksekusi](https://bybit-exchange.github.io/docs/v5/order/execution).
Ketersediaan fitur pada akun simulasi dijelaskan di [Bybit Demo](https://bybit-exchange.github.io/docs/v5/demo).

Penerimaan operasional Demo memerlukan bukti entry, status PROTECTED, review
valid dan ledger CLOSED. Periksa juga recovery, cakupan data dan jurnal exchange.
Ketiadaan status submit berulang di jurnal lokal tidak membuktikan semua order
exchange sudah teratribusi. Uji preview tidak membuktikan jalur tulis.
