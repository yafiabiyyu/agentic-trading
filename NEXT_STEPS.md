# Langkah selanjutnya

## Tersedia untuk diuji

- [Streaming beberapa pair](docs/operasi-demo.md#streaming-beberapa-pair) memakai
  pemindaian berkala dan WebSocket publik. Gunakan `watch --top 5` untuk memantau
  harga atau tambahkan `--analyze` untuk memproses penutupan 15m dengan Agno.
- [Riwayat siklus](docs/operasi-demo.md#memeriksa-riwayat-siklus) menampilkan
  kegagalan, tindakan agent dan penolakan risiko melalui `history`.
- Provider menggunakan OpenAI Like. URL localhost di `.env.example` hanya contoh.
  Atur `LLM_BASE_URL` sesuai gateway OmniRoute yang digunakan.
- Git sudah aktif. `.env`, folder `.claude/` dan database SQLite baru di
  `data/` diabaikan. File `data/demo.sqlite3` sudah dilacak dari commit awal.
  Hindari menyertakan perubahannya saat commit. Menambahkan pola ignore tidak
  menghapus riwayat file tersebut.

## Verifikasi operasional yang masih terbuka

1. Periksa hasil `watch --analyze` di gateway terkonfigurasi pada beberapa
   penutupan berturut-turut. Periksa `error_code` dan `run_id` bila analisis gagal.
   Uji harga publik dan keputusan simulasi belum membuktikan respons provider.
2. Uji satu siklus tulis terkontrol di akun Demo saat diizinkan. Periksa
   pengaturan leverage Cross, fill, proteksi, review, close dan ledger sesuai
   [panduan Demo](docs/entry-demo.md). Keputusan WAIT atau penolakan risiko
   tidak membuktikan alur eksekusi berhasil.
3. Sebelum eksperimen forward, tentukan periode, biaya, target jumlah trade
   dan kriteria pembanding. Lihat [tahap 5](docs/implementation-plan.md#5-forward-demo-dan-perbandingan).
