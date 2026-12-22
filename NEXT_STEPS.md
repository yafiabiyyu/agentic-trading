# Status verifikasi MVP

Kode untuk [lima tahap implementasi](docs/implementation-plan.md) tersedia.
Status operasional masih memerlukan bukti dari transaksi Demo dan periode
pengamatan yang selesai.

## Verifikasi 22 Desember 2026

- Verifikasi terakhir meluluskan 157 tes lokal. Gunakan CI dan `uv run --locked pytest -q` untuk jumlah terkini. Cakupannya meliputi recovery setelah timeout submit, cancel bersamaan dengan
  fill, proteksi hilang, partial fill, biaya, funding, jurnal, review dan
  pemisahan periode eksperimen. Lihat [tes eksperimen](tests/integration/test_forward.py)
  serta [tes eksekusi](tests/integration/test_trading.py).
- GET akun Demo berhasil memeriksa mode Cross, One-Way, order, posisi, fill
  dan ekuitas. Saat pemeriksaan, tidak ada posisi atau order aktif.
- Dry-run menerima tiga keputusan dari OmniRoute. Pada satu siklus ZEC SHORT
  ditolak karena deviasi entry. Pada siklus lain ZEC SHORT terpilih, sementara
  dua kandidat lain menghasilkan WAIT. Keduanya menggunakan database sementara.
- Pemeringkatan melalui OmniRoute berhasil pada dua proposal buatan. Review
  HOLD dan CLOSE serta refleksi berhasil pada data posisi simulasi. Ini belum
  menguji pengiriman order.
- Replay 35 keputusan sumber dari salinan jurnal memberikan hasil identik
  secara online dan offline dengan input yang sama. Sampel ini berisi eksperimen
  campuran dan tidak dihitung sebagai pengamatan forward terdaftar.
- `watch --analyze` dengan database sementara menghasilkan enam keputusan valid
  melalui OmniRoute dari dua penutupan berturut-turut. Pada 08.15 WIB, BTW
  dan ZEC menghasilkan SHORT, ANT menghasilkan WAIT. Pada 08.30 WIB, HYPE
  dan ZEC menghasilkan SHORT, HOME menghasilkan WAIT.
- Pada jalur preview eksperimen 08.30 WIB, HOME menghasilkan WAIT dan dua
  respons model terpotong di batas 2500 token. Jurnal mencatat kegagalan
  serta nol intent. Batas default analisis dinaikkan menjadi 5000 token dan
  review posisi memakai 4096 token. TTL serta batas risiko tetap sama.
- Uji ulang dengan konfigurasi akhir pada candle 08.30 WIB menghasilkan tiga
  respons valid. HOME WAIT, HYPE SHORT ditolak karena `LOW_REWARD_RISK`, dan
  ZEC SHORT terpilih di preview. Quote yang dipakai pada kedua pengujian
  berbeda. Satu uji ulang belum membuktikan semua respons akan selalu valid.

## Tersedia untuk diuji

- [Streaming beberapa pair](docs/operasi-demo.md#streaming-beberapa-pair) memakai
  pemindaian berkala dan WebSocket publik. Gunakan `watch --top 5` untuk memantau
  harga atau tambahkan `--analyze` untuk memproses penutupan 15m dengan Agno.
- [Riwayat siklus](docs/operasi-demo.md#memeriksa-riwayat-siklus) menampilkan
  kegagalan, tindakan agent dan penolakan risiko melalui `history`.
- Provider menggunakan OpenAI Like. URL localhost di `.env.example` hanya contoh.
  Atur `LLM_BASE_URL` sesuai gateway OmniRoute yang digunakan.
- [Eksperimen holdout dan forward](docs/eksperimen-forward.md) membekukan
  parameter sebelum observasi. Gunakan `experiment-report` untuk menilai
  cakupan data dan kualitas keputusan per periode.
- File database operasional dikeluarkan dari indeks Git tanpa menghapus salinan kerja. Riwayat commit lama masih memuat versi sebelumnya.
- [Panduan pengamanan Demo](docs/pengamanan-demo.md) mencakup migrasi, kontrol, watchdog dan audit ledger.

## Bukti verifikasi pengamanan

- Pemeriksaan GET pada posisi Demo yang sudah ada menemukan ukuran yang cocok, order entry serta dua trigger reduce-only Full dengan parent yang benar. Rekonsiliasi pada backup sementara menghasilkan PROTECTED. WebSocket privat berhasil terhubung.
- Analisis publik SUI melalui OmniRoute dengan `entry_scan_v3` menghasilkan empat ID bukti, nol koreksi dan nol intent. Review `review_v4` pada posisi SUI simulasi juga sukses dengan empat ID, nol koreksi dan nol intent. Kedua pemeriksaan memakai database sementara.
- Uji gangguan meliputi order ambigu, fill asing, close parsial, sisa rugi harian, keterlambatan wallet, proteksi hilang, penguncian ledger, watchdog dan bootstrap. Pengujian ini tidak mengirim order baru.

## Verifikasi operasional yang masih terbuka

1. Setelah migrasi dari proses lama, verifikasi siklus tulis terkontrol dengan versi baru saat diizinkan. Periksa
   pengaturan leverage Cross, fill, proteksi, review, close dan ledger sesuai
   [panduan Demo](docs/entry-demo.md). Keputusan WAIT atau penolakan risiko
   tidak membuktikan alur eksekusi berhasil.
2. Sebelum eksperimen forward, tentukan periode, biaya, target jumlah trade
   dan kriteria pembanding. Lihat [tahap 5](docs/implementation-plan.md#5-forward-demo-dan-perbandingan).
