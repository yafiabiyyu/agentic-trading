# Penyimpanan candle dan kontrak tools

## Storage

Migrasi SQLite versi 2 menambahkan `candles` dan `decisions` tanpa
mengubah payload pada `market_snapshots`. Migrasi otomatis membackfill candle
dari snapshot terdahulu. Kunci candle adalah exchange, simbol unified CCXT,
timeframe, dan timestamp pembukaan dalam milidetik UTC. OHLCV disimpan sebagai
decimal string. Koreksi yang lebih baru melakukan upsert; observasi lama tidak
menimpa koreksi baru. Simpan snapshot dan candle dalam satu transaksi.

Saat cache belum lengkap, collector meminta 500 candle closed plus kemungkinan
candle forming. Setelah lengkap, collector mengambil dari dua candle sebelum
candle closed terakhir, menggabungkan cache, memvalidasi gap/freshness, lalu
menghitung ulang indikator pada 500 candle terakhir. Jika offline lama, rentang
fetch kembali meliputi jendela 500 terbaru. Cache bukan sumber replay historis:
koreksi mungkin baru diketahui kemudian; replay harus memakai snapshot immutable.
Gap yang belum terisi menyebabkan kegagalan snapshot, bukan imputasi harga.

Payload snapshot baru memakai schema versi 3 dan dapat memuat kondisi akun.
Snapshot schema 2 masih dapat dibaca tools. Schema 1 tetap tersimpan dan candle
dibackfill, tetapi tools meminta pengambilan snapshot baru karena konteks tren
belum tersedia pada versi tersebut. Versi database dan versi payload terpisah.

```powershell
uv run bybit-agent snapshot --config configs/demo.example.toml
# Opsional: bekukan juga kondisi akun Demo menggunakan .env lokal.
uv run bybit-agent snapshot --config configs/demo.example.toml --account
```

Cutoff adalah batas data candle; pengambilan akun menggunakan keadaan saat
request dan mencatat `observed_at` tersendiri. `collected_at` menandai akhir
pengumpulan. Ini bukan snapshot atomik seluruh exchange. Tanpa `--account`,
tool akun mengembalikan status `not_collected`; tidak menganggap akun kosong.

## Lima tool dasar dan konteks pasar opsional

| Callable | Argumen | Isi data |
|---|---|---|
| get_trend_context | Tidak ada | Tren, measurements dan ema_checks untuk 15m, 1h, 4h |
| get_market_context | Tanpa argumen, jika tersedia | Bid, ask, mark, funding dan timestamp hasil pembacaan ketika preflight atau review |
| get_candles | timeframe 15m/1h/4h; limit 1–100, default 50 | OHLCV closed, urut lama ke baru |
| get_indicators | timeframe 15m/1h/4h | Nilai indikator, parameters, source_candles |
| get_account_state | Tidak ada | status dan state akun yang dibekukan |
| get_recent_decisions | limit 1–20, default 5 | Keputusan simbol sama, tersedia <= cutoff |

Input tervalidasi Pydantic: timeframe di luar allowlist, batas berlebih,
limit bertipe string/bool, atau argumen ekstra ditolak. Simbol dan snapshot ID
diikat saat konstruksi, sehingga model tidak bisa memilih data lain.

Semua respons JSON memiliki `evidence_id`, `snapshot_id`, `symbol`, `cutoff`,
`collected_at`, dan `data`. Evidence ID diturunkan dari hash snapshot ID, nama
tool dan isi data. Respons berulang dengan input/hasil sama menghasilkan ID sama.
Tools tidak memberikan sinyal deterministik atau mengeksekusi order.

```python
from pathlib import Path
from bybit_agent.agent.tools import SnapshotTools, tool_output_schemas

from bybit_agent.config import load_settings

tools = SnapshotTools(load_settings().storage.database_path, "<snapshot_id dari CLI>")
print(tools.get_trend_context())
print(tools.get_candles(timeframe="15m", limit=5))
print(tools.get_account_state())
schemas = tool_output_schemas(include_market=True)  # JSON Schema output tiap tool

# Saat integrasi Agno tahap berikutnya:
# agent = Agent(..., tools=tools.as_agno_tools())
```

Saat tools dikonstruksi, snapshot dan riwayat keputusan dimuat sekali ke memori
privat. Pemanggilan berikutnya tidak mengakses jaringan atau menulis database.
Perubahan cache, record keputusan baru, atau modifikasi objek hasil oleh caller
tidak mengubah data sesi. Tidak ada tool SQL, arbitrary Python, secret atau
pengiriman order yang didaftarkan. Agno sekarang terintegrasi dan diuji dengan
HTTP mock; panduan provider aktual ada di [agent-analysis.md](agent-analysis.md).
Adapter `as_agno_tools` menserialisasikan hasil sebagai JSON agar representasi
Python dict tidak bocor ke format tool message provider.

Tabel `decisions` dan fungsi `save_decision` menyediakan jurnal ringkasan awal.
Waktu `available_at` wajib sadar timezone dan tidak mendahului pengumpulan
snapshot sumber. Writer agent menetapkannya pada waktu
hasil benar-benar tersedia; jangan memakai waktu candle sebagai waktu keputusan.
`analyze-once` mengisi jurnal setelah validasi sukses. SQLite schema saat ini
`user_version=5` dengan payload snapshot schema v3. Tabel `events` menyimpan
riwayat siklus. Migrasi dari versi 4 menambahkan `experiments`, `experiment_results`,
`position_samples` dan `reflections`. Riwayat kosong adalah hasil valid.
