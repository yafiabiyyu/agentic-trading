# CLAUDE.md — modul `execution/`

Jalur tulis satu-satunya di project ini (Demo Cross). Mencakup
`execution/engine.py`, `execution/monitor.py`, `exchange/demo.py` (DemoTransport),
dan `storage/intents.py`. Agent TIDAK pernah masuk jalur ini; hanya keputusan yang
lolos validasi + risk engine yang boleh dipublikasikan ke sini.

## Transport tulis (`exchange/demo.py`)

- Hanya 3 endpoint POST yang diizinkan: `v5/order/create`, `v5/order/cancel`,
  `v5/position/set-leverage`. Host dipaksa `api-demo.bybit.com`.
- OrderLinkId wajib pola `bae`/`bac` + 32 hex (`ba[ec][0-9a-f]{32}`); tanpa pola
  ini request ditolak.
- Jangan menambah endpoint write apa pun.

## State machine intent (`storage/intents.py`)

```
PREPARING → SUBMITTING → ACKNOWLEDGED → PARTIALLY_FILLED/PROTECTED → CLOSING → CLOSED
                                  └→ UNKNOWN → RECOVERY_REQUIRED
```

- Indeks `one_active_position`: hanya satu posisi aktif per akun demo.
- Intent durable ditulis SEBELUM submit; jurnal tidak boleh dihapus.

## Larangan keras

- JANGAN pernah me-retry order ambigu: status UNKNOWN → jalankan `reconcile`,
  bukan submit ulang (risiko posisi ganda).
- JANGAN hapus jurnal/intent.
- Close hanya reduce-only; jangan pernah mengubah stop/target posisi yang hidup.
- `quiet_provider_logs()` tetap aktif; polling posisi terpisah dari review HOLD/CLOSE.

## Monitor (`execution/monitor.py`)

- Review HOLD/CLOSE tiap penutupan 15m saat posisi PROTECTED (via `agent/review.py`).
- Close paksa (reduce-only) saat proteksi hilang atau MAX_HOLDING terlampaui.
- `RECOVERY_REQUIRED` memicu alert dan polling dengan jeda terbatas. Pertahankan lock hingga state terverifikasi.
- Sebelum entry berikutnya, ledger CLOSED wajib cocok dengan transaction log. Lihat `docs/pengamanan-demo.md`.
