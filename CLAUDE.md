# CLAUDE.md — bybit-demo-agent

Agent pengambil keputusan trading read-only untuk Bybit Demo Trading (USDT linear
perpetual). Snapshot 15m/1h/4h dari 500 candle closed dibekukan ke SQLite, lalu
satu kali analisis Agno memaksa tool calling (5 tools read-only ber-evidence ID),
memvalidasi `EntryDecision` (LONG/SHORT/WAIT), memberi maksimal satu kesempatan
koreksi, dan hanya mempublikasikan keputusan yang valid. Eksekusi Demo Cross
terpisah dari agent. Baca `docs/operasi-demo.md` untuk alur operasional. Project belum
memiliki Git repo.

## Perintah verifikasi

```powershell
uv sync --locked
uv run ruff check src tests
uv run pytest -q
uv run pytest tests/unit/test_foundation.py -q   # satu test
uv run bybit-agent diagnose --config configs/demo.example.toml  # smoke manual, butuh jaringan
```

## Peta tugas ke lokasi

| Tugas | Lokasi |
|---|---|
| Command baru | `src/bybit_agent/cli.py` |
| Setting baru | `src/bybit_agent/config.py` (+ `configs/demo.example.toml`, `.env.example`) |
| Endpoint Bybit | `src/bybit_agent/exchange/bybit_ccxt.py` |
| Candle/timeframe/indikator | `src/bybit_agent/market/snapshots.py` |
| Bentuk snapshot | `src/bybit_agent/domain/models.py` |
| Tool agent baru | `src/bybit_agent/agent/tools.py` |
| Gaya analisis | `src/bybit_agent/agent/prompts/entry_v3.md` + `PROMPT_VERSION` |
| Provider/format API | `src/bybit_agent/agent/factory.py` |
| Field keputusan | `src/bybit_agent/agent/schemas.py` |
| Timeout/koreksi/audit | `src/bybit_agent/agent/analysis.py` |
| Storage/migrasi | `src/bybit_agent/storage/database.py` |

## Invariant dan gotcha

- Transport read-only: hanya GET, allowlist `PUBLIC_PATHS`/`PRIVATE_PATHS`, host
  dipaksa; jangan menambah endpoint write.
- Public = mainnet (`api.bybit.com`), private = demo (`api-demo.bybit.com`);
  jangan aktifkan sandbox.
- Snapshot hanya candle closed; 500 candle untuk warm-up EMA200; jangan mengubah
  `CLOSED_CANDLES`/`INTERVALS` tanpa ikut memperbarui literal di config/tools/runner.
- `Snapshot.schema_version=3`, DB `user_version=4`. Snapshot schema 1 ditolak tools.
  Migrasi bertahap 0→2→3→4 menjaga payload historis.
- `finish_analysis_run` hanya valid untuk run berstatus RUNNING; keputusan hanya
  dipublikasikan saat SUCCEEDED; run gagal tidak boleh menulis `decisions`.
- Evidence ID harus ada di sesi tool; maksimal 1 koreksi dan hanya untuk
  ValidationError/UNKNOWN_EVIDENCE/MISSING_TREND_EVIDENCE/EMA_COMPARISON_MISMATCH.
- Geometri: LONG `stop < entry < target`; SHORT `target < entry < stop`;
  WAIT semua plan null.
- Jangan pernah log/echo secret, raw provider error, atau raw input Pydantic —
  ikuti pola sanitasi yang sudah ada di `cli.py`/`analysis.py`.
- `quiet_provider_logs()` mematikan logger Agno; jangan hapus.
- Secret di `.env`; `.env` di-gitignore — jangan dibaca/di-commit.

## Aturan kerja

- Package manager hanya uv (`uv sync --locked`, `uv run`); tidak ada pip/requirements.txt.
- Semua kontrak internal Pydantic v2 `Model` (`extra="forbid"`, `allow_inf_nan=False`);
  `Decimal` untuk harga/quantity.
- Konfigurasi: prefix env `TRADING_`, delimiter nested `__`; prioritas CLI > env >
  `.env` > TOML > default; secret pakai `SecretStr`, `exclude=True`.
- Ikuti aturan import antar-modul (`docs/project-structure.md`): domain tidak
  mengimpor Agno/CCXT; risk hanya bergantung pada domain+konfigurasi; exchange
  tidak memanggil agent; agent tidak memanggil execution.
- Prompt baru = file versi baru + bump `PROMPT_VERSION` (jangan edit `entry_v1.md`
  yang hash-nya sudah diaudit).
- Bahasa dokumentasi: Indonesia; komentar/docstring kode: Inggris.

## Definisi selesai

`ruff check src tests` bersih + `pytest -q` lulus + (bila menyentuh provider/CCXT)
smoke test nyata — mock tidak membuktikan kompatibilitas upstream.

## Penunjuk

- `README.md` — setup dan alur penggunaan.
- `docs/current-flows.md` — acuan perilaku aktual.
- `docs/architecture.md` — rancangan target (jangan dikira implementasi).
- `docs/code-navigation.md` — rantai pemanggilan dan panduan modifikasi.
- `NEXT_STEPS.md` — temuan dan tindak lanjut yang menunggu keputusan pemilik project.
