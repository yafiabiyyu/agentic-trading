# Pengamanan dan operasi Bybit Demo

Perintah berikut memakai database yang sama dengan bot. Gunakan direktori kerja, file TOML dan variabel lingkungan yang sama pada semua terminal. Jika memakai TOML, tambahkan `--config configs/demo.example.toml` pada setiap perintah sesuai file yang dipilih.

## Pindah dari proses versi lama

1. Periksa akun Demo dan `uv run --locked bybit-agent reconcile`. Saat posisi aktif, pertahankan pemantau lama sampai posisi selesai atau rencanakan pengalihan yang diawasi. Kode lama tidak mengenal lock, heartbeat, atau mode kontrol baru.
2. Hentikan proses lama sebelum memulai proses baru yang bisa menulis. Jangan jalankan dua versi terhadap satu akun. Ctrl+C menghentikan pemantauan. SL dan TP di exchange perlu tetap diverifikasi.
3. Buat backup ke direktori lokal privat di luar Git dan OneDrive. Perintah ini menggunakan SQLite online backup, menolak file tujuan yang sudah ada dan menjalankan `integrity_check`.
   
   ```powershell
   uv run --locked bybit-agent backup --to "$env:LOCALAPPDATA\BybitAgent\journal-01.sqlite3"
   ```

4. Untuk migrasi, buat salinan akhir ketika semua proses sudah berhenti dan akun sudah diverifikasi flat. Atur `TRADING_STORAGE__DATABASE_PATH` di `.env` ke **path absolut** salinan tersebut. Periksa `history`, `reconcile` dan `preflight` dari lokasi baru. Simpan jurnal sumber dan backup secara privat. Jangan membuat database kosong untuk mengatasi kegagalan rekonsiliasi.
5. Instalasi baru memakai `~/.bybit-demo-agent/demo.sqlite3`. Bila `data/demo.sqlite3` sudah ada, aplikasi tetap menggunakannya kecuali ada override eksplisit. Backup tidak mengubah pengaturan. File lama yang pernah masuk Git masih ada di riwayat commit.
6. Gunakan satu akun Demo khusus, satu pengguna OS dan satu mesin. Lock OS dilepaskan saat proses mati. Lock ini juga membatasi dua proses CLI penulis yang menunjuk database berbeda. Jurnal diikat ke hash API key saat CLI penulis pertama dijalankan. Penggantian key memerlukan verifikasi operator atas akun dan jurnal. Lock lokal tidak mencakup mesin lain atau aktivitas manual.

## Pemeriksaan dan kontrol

```powershell
uv run --locked bybit-agent health
uv run --locked bybit-agent health --prometheus
uv run --locked bybit-agent history --limit 20
uv run --locked bybit-agent reconcile
uv run --locked bybit-agent watchdog
```

`health` membaca SQLite tanpa migrasi. Kode keluar 2 berarti ada kondisi kritis, termasuk supervisor tidak aktif, wallet kedaluwarsa, ledger tertunda atau pemulihan yang belum tuntas. Proses lama atau bot yang sengaja dimatikan tidak mengeluarkan heartbeat. Pada jurnal lama dengan posisi aktif, `STALE_SUPERVISOR`, `STALE_WALLET` dan `REST_FALLBACK` dapat muncul walaupun proteksi di Bybit masih aktif. Jangan menjalankan watchdog berizin tulis sampai proses lama berhenti. Gunakan `reconcile` untuk status akun saat ini. Status lokal saja tidak memastikan keadaan exchange.

`watchdog` tanpa konfirmasi mengamati perubahan setiap 10 detik. Dengan `--confirm-demo` dan `demo_enabled=true`, watchdog boleh mengambil alih **intent yang sudah ada** jika supervisor kedaluwarsa dan lock berhasil didapat. Jalankan watchdog di proses kedua hanya sesudah migrasi. Ia tidak memulai entry dan tidak mematikan proses yang macet. Jika lock masih dipegang, periksa proses pemilik sebelum memutuskan restart.

| Perintah setelah `uv run --locked bybit-agent` | Efek |
|---|---|
| `control --mode PAUSE_ENTRY` | Blokir entry baru. Pemantauan, review dan exit normal tetap berjalan. |
| `control --mode CLOSE_ONLY --confirm-demo` | Minta penutupan posisi milik bot dengan reduce-only dan blokir entry. |
| `control --mode EMERGENCY --confirm-demo` | Prioritaskan pembatalan sisa entry aktif yang teridentifikasi dan penutupan terverifikasi. Tetap terkunci. |
| `control --mode RUNNING --confirm-demo` | Izinkan entry setelah operator memeriksa akun. Ditolak selama masih ada ledger tertunda. |
| `reconcile --confirm-demo` | Lanjutkan pengawasan intent aktif dengan izin cancel entry dan close reduce-only. |
| `audit-ledger --intent-id ID` | Cocokkan ledger posisi tertutup dengan transaksi Demo melalui GET dan catat hasilnya secara lokal. |

Kontrol hanya mengubah jurnal. Efek pada exchange memerlukan supervisor aktif yang sudah diberi izin tulis. Permintaan yang sedang dikirim dapat selesai setelah mode berubah. Semua POST tetap dibatasi pada tiga endpoint Demo. Tidak ada opsi mainnet untuk order.

## Operasi berkelanjutan

Setelah validasi dan persetujuan operator, dua perintah berikut dapat **mengubah akun Demo**. Jalankan pada terminal terpisah dengan satu jurnal.

```powershell
uv run --locked bybit-agent run-demo --scan --continuous --confirm-demo
uv run --locked bybit-agent watchdog --confirm-demo
```

Gunakan process manager OS untuk memulai ulang proses yang keluar, dengan jeda dan batas restart. Pasang pemeriksaan independen untuk mesin mati atau koneksi hilang. Ekspor `health --prometheus` ke kolektor lokal secara atomik. Peringatkan operator ketika `bybit_demo_healthy` bernilai nol, metrik hilang, atau latensi supervisor mendekati tenggat proteksi. Catat juga `bybit_demo_rest_fallback`, umur wallet dan jumlah ledger tertunda. Peringatan kritis tersedia sebagai JSON dan di tabel `alerts`. Pengiriman notifikasi keluar memerlukan konfigurasi layanan monitoring sendiri.

| Gejala | Tindakan |
|---|---|
| `STALE_SUPERVISOR`, `STALE_WALLET` | Cek pemilik lock, jam OS, akses Demo, margin dan SL/TP aktual. Hentikan entry selama investigasi. |
| `BYBIT_PRIVATE_COOLDOWN` | Akses HTTP privat ditolak (403). Periksa `private_resume_at` pada `health` dan cek proteksi dari aplikasi Demo bila tersedia. Hindari menyalakan klien lain atau menghapus jurnal untuk mengulang request. |
| `REST_FALLBACK` | Periksa WebSocket privat dan latensi REST. Rekonsiliasi tetap menggunakan data REST. |
| `UNKNOWN`, `CLOSE_UNRESOLVED` | Cari order lewat orderLinkId, riwayat dan fill. Jangan mengirim ulang order ambigu. |
| `FOREIGN_POSITION`, `POSITION_REPLACED`, `UNATTRIBUTED_FILL` | Bandingkan arah, jumlah, identitas posisi serta parent order. Bot menahan lock. Jangan memaksa jurnal menjadi CLOSED. |
| `LEDGER_UNVERIFIED` | Tunggu transaksi tersedia, jalankan audit ulang. Selidiki selisih ID, biaya, funding dan cash flow. Hanya hasil MATCHED yang melepas penguncian ledger. |
| `DAILY_LOSS_LIMIT` | Periksa ekuitas dan transfer hari UTC itu. Pemulihan ekuitas tidak menghapus blokir harian. |

## Saat Bybit membatasi akses

HTTP 403 dapat memiliki beberapa penyebab. Lihat [kode error Bybit](https://bybit-exchange.github.io/docs/v5/error) dan [aturan pembatasan akses](https://bybit-exchange.github.io/docs/v5/rate-limit). Pada GET privat yang menerima 403, klien Demo mencatat jeda minimal 610 detik atau lebih sesuai respons server. Jeda tersimpan di jurnal dan berlaku juga setelah proses dimulai ulang. Supervisor tetap memegang lock dan menulis heartbeat. Selama jeda, perubahan posisi tidak bisa diverifikasi dan close dari aplikasi dapat tertunda. Pemeriksaan lokal `health` tetap berjalan. Setelah jeda, rekonsiliasi memeriksa posisi, order dan fill sebelum melanjutkan. Penolakan berulang memerlukan pemeriksaan akses oleh operator.

Untuk intent v5 lama tanpa metadata instrumen, pemantau dapat memakai aturan instrumen dari pemeriksaan risiko yang disetujui terakhir sebelum submit untuk simbol dan keputusan yang sama. Jalur ini mengurangi ketergantungan pada API market saat memulihkan pengawasan.

## Cara kerja perlindungan

- [Supervisor](../src/bybit_agent/execution/monitor.py) mengawasi satu intent. Analisis review dan sampling wallet berjalan di worker terpisah. Satu klien wallet dipakai sepanjang pemantauan tanpa memuat instrumen setiap 30 detik. Saat terjadi kegagalan berulang, supervisor mengurangi frekuensi polling dan tetap melakukan rekonsiliasi.
- [Notifikasi privat Demo](../src/bybit_agent/exchange/private_stream.py) membangunkan supervisor pada pembaruan order, posisi, dan eksekusi. Event ganda tidak mengirim POST. REST mengisi kembali riwayat dan memverifikasi posisi. Data publik memakai mainnet sesuai [pemisahan layanan Bybit Demo](https://bybit-exchange.github.io/docs/v5/demo).
- [Engine](../src/bybit_agent/execution/engine.py) memeriksa posisi sebelum membaca histori. Posisi terverifikasi yang kehilangan proteksi bisa ditutup walau histori gagal. Kedua trigger harus Full, Market, LastPrice, reduce-only, satu arah, belum terpicu, terhubung ke entry dan menutup seluruh ukuran. Lihat [field order Bybit](https://bybit-exchange.github.io/docs/v5/order/open-order).
- [Atribusi](../src/bybit_agent/execution/fills.py) memeriksa identitas entry, exit, parent TP/SL dan volume. Konflik ID serta transaksi asing ditolak sebelum disimpan. Close lanjutan hanya boleh untuk residu yang cocok dengan fill dan order reduce-only yang sudah final. ID dibuat baru sebelum setiap pengiriman. Batas default tiga upaya termasuk close pertama. Timeout tidak memberikan izin mengulang.
- [Audit ledger](../src/bybit_agent/execution/audit.py) membandingkan trade ID, order ID, arus kas, fee, funding dan net dengan [transaction log](https://bybit-exchange.github.io/docs/v5/account/transaction-log). Status CLOSED dan kunci audit dicatat atomik. Ketidaksesuaian atau data yang belum tersedia tetap menghalangi entry. Toleransi nilai agregat 0,000001 USDT.
- Schema inti SQLite tetap v5 dengan tabel tambahan `runtime` dan `alerts` saat dibutuhkan. Snapshot v3 menyimpan aturan instrumen opsional. Snapshot dengan checksum salah atau waktu akun yang tidak dapat diverifikasi ditolak untuk analisis.

## Batas risiko dan validasi

[Risk engine](../src/bybit_agent/risk/engine.py) menghitung batas terkecil dari kalkulator, biaya, anggaran rugi, margin, notional, stress dan aturan instrumen. Leverage acuan tetap mengikuti kalkulator dan maksimum tier Bybit. Leverage efektif dihitung dari notional dibagi ekuitas. Bot memeriksa [saldo dan rasio margin akun](https://bybit-exchange.github.io/docs/v5/account/wallet-balance) sebelum entry.

Default tambahan adalah IMR di bawah 50%, MMR di bawah 30%, jarak mark terhadap mid maksimal 50 bps, stop minimal 10 bps dan stress tambahan 50 bps dengan anggaran 0,5% ekuitas. Nilai ini asumsi pengujian. Posisi, open order, pinjaman USDT, atau initial margin lain dapat memblokir entry. Dana Cross tetap dipengaruhi seluruh akun. Hindari transfer saat pengamatan.

Sisa rugi harian memakai ekuitas saat ini dikurangi 99% ekuitas pertama yang tercatat pada hari UTC untuk batas default 1%. Risiko awal dan estimasi rugi stress dibatasi oleh sisa ini. Bila waktu funding diketahui dan tercakup oleh holding, engine mencadangkan biaya merugikan berdasar rate saat ini. Rate dapat berubah. [Hitung ulang setelah fill](../src/bybit_agent/risk/postfill.py) memakai VWAP, fee nyata dan biaya exit estimasi. Pelanggaran dapat memicu reduce-only. Stop, polling, slippage dan stress tidak menjamin batas kerugian.

Sebelum menilai otomatis penuh, periksa bukti entry, proteksi, restart, review, partial close dan ledger MATCHED dari transaksi Demo yang diizinkan. Lakukan latihan gangguan jaringan dan uji layanan dalam jangka panjang. Hasil pengujian lokal tidak membuktikan profitabilitas atau kesiapan live.
