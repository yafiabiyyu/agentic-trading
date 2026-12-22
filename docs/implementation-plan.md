# Tahapan implementasi

Panduan menjalankan tahap 1–4 tersedia di [operasi Demo](operasi-demo.md).
Tes lokal mencakup simulasi exchange. Verifikasi tulis aktual pada akun Demo
dan pengamatan forward jangka panjang masih diperlukan untuk penerimaan operasional.

Implementasi tahap 5 tersedia melalui [panduan eksperimen](eksperimen-forward.md).
Lihat [status verifikasi](../NEXT_STEPS.md) untuk membedakan hasil simulasi,
pengujian provider, dan bukti dari akun Demo.

## 1. Fondasi dan data read-only

Buat pyproject/uv.lock dengan uv, kontrak Pydantic v2, konfigurasi BaseSettings
dari pydantic-settings, SQLite migrations, port exchange dan adapter
CCXT demo. Tambahkan CLI diagnose dan snapshot builder. Belum mengirim order.

Selesai jika private URL terverifikasi demo, akun/mode/market terbaca, snapshot
15m/1h/4h hanya memuat candle closed, dan indikator tidak memakai data masa depan.
Uji warm-up NaN, gap, duplicate candle, boundary close dan salah routing.

## 2. Keputusan agent tanpa eksekusi

Implementasikan tools snapshot, prompt versioning, Pydantic schema dan journal.
Provider model dipilih lewat konfigurasi, dengan uji tools + structured output.

Selesai jika analyze-once menghasilkan LONG/SHORT/WAIT dengan evidence valid,
timeout/tool budget bekerja, invalid response tidak mencapai execution,
dan seluruh keputusan bisa ditelusuri ke snapshot/config yang tersimpan.

## 3. Risk engine dan execution state machine

Implementasikan sizing, exposure/loss limits, durable intents, reconciliation,
protective orders, reduce-only close dan pemulihan restart.

Uji fake exchange untuk timeout sesudah order diterima, duplicate events,
partial fill bersamaan cancel, stale account, missing stop, dan API outage.
Periksa sizing terhadap contractSize, rounding dan minimum quantity.

Selesai jika skenario tersebut tidak membuat order ganda atau memperbesar posisi
saat close, serta state UNKNOWN/RECOVERY_REQUIRED terlihat jelas. Lanjutkan uji
kontrak terautentikasi pada akun Demo saja untuk membuktikan mapping CCXT/Bybit
dan proteksi bekerja; jangan menyimpulkan dari mock saja.

## 4. Review posisi dan evaluasi

Implementasikan HOLD/CLOSE, batas holding time deterministik, biaya/funding,
trade ledger, net R, equity curve, drawdown dan laporan per versi.

Uji metrik memakai ledger kecil dengan hasil hitung manual yang diketahui,
termasuk short, fee, funding, partial fills dan trade tanpa profit/loss.
Reflection tidak dapat mengubah prompt atau konfigurasi aktif.

## 5. Forward demo dan perbandingan

Jalankan unattended demo dengan monitoring, simpan kegagalan dan laporan.
Bandingkan agent dengan baseline serta versi sebelumnya pada holdout dan forward
window yang disepakati. Jumlah trade, durasi, biaya, dan limit kelayakan ditetapkan
sebelum eksperimen, bukan setelah melihat hasil. Profit beberapa trade bukan
kriteria penerimaan operasional.

MVP selesai secara operasional jika siklus entry-review-close tercatat utuh,
recovery teruji, tidak ada jalur private mainnet, proteksi diverifikasi, dan
laporan biaya/kualitas keputusan tersedia. Kelayakan ekonomi dinilai terpisah;
MVP tidak memiliki mode live atau promosi live otomatis.
