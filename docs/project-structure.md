# Struktur project MVP

Entrypoint berada di `src/bybit_agent/cli.py`. Lihat [navigasi fungsi](code-navigation.md)
untuk mengikuti satu perintah dari parser sampai hasil, dan [panduan agent](panduan-agent.md)
untuk menjalankannya.

```text
trading-agent/
├── pyproject.toml, uv.lock, .python-version
├── configs/demo.example.toml
├── .env.example
├── src/bybit_agent/
│   ├── cli.py, commands.py, config.py, diagnostics.py
│   ├── scheduler.py, watch.py, opportunities.py
│   ├── domain/        models.py, trading.py
│   ├── market/        snapshots.py, universe.py
│   ├── exchange/      bybit_ccxt.py, demo.py, port.py, public_stream.py, private_stream.py
│   ├── agent/
│   │   ├── factory.py, tools.py, facts.py, schemas.py
│   │   ├── analysis.py, ranking.py, review.py, probe.py
│   │   ├── comparison.py, reflection.py
│   │   └── prompts/   entry_v3, entry_scan_v4, ranking_v1, review_v5, reflection_v1
│   ├── risk/          calculator.py, engine.py, postfill.py
│   ├── execution/     engine.py, monitor.py, fills.py, audit.py, watchdog.py
│   ├── storage/       database.py, operations.py, intents.py, control.py, backup.py
│   └── evaluation/    simulator.py, replay.py, quality.py, experiment.py, forward.py, inference.py
├── tests/             unit dan integration
├── data/              jurnal SQLite lokal
└── docs/              dokumentasi dan prosedur operasi
```

`market` membekukan data dan menghitung indikator. `agent` membaca snapshot
melalui tools dan memvalidasi respons model. `opportunities` menyaring rencana
sebelum ranking. Hanya `execution` memakai broker Demo setelah pemeriksaan risiko.
`storage` mencatat snapshot, keputusan, eksperimen, intent, fill dan sampel.
`evaluation` memisahkan simulasi dari hasil aktual Demo. Jalur refleksi dan
pembanding tidak menerbitkan keputusan entry.

## Package management dan konfigurasi

Gunakan **uv** untuk pengelolaan Python, virtual environment, dependency dan
lockfile. Dependency dideklarasikan di `pyproject.toml`; commit `uv.lock`.
Workflow implementasi: `uv python pin 3.12`, `uv add` untuk runtime dependency,
`uv add --dev` untuk tooling, `uv sync --locked` untuk environment reproducible,
dan `uv run` untuk CLI/test. Hindari workflow dependency terpisah lewat pip atau
requirements.txt. Package tahap 1 sudah diinisialisasi.

Gunakan **Pydantic v2** `BaseModel` untuk snapshot, event, keputusan agent,
hasil tools, risk verdict dan execution intent. Gunakan validator lintas-field
untuk konsistensi LONG/SHORT/WAIT, timestamp UTC dan nilai harga yang finite.
Gunakan Decimal untuk nilai uang/quantity serta `extra="forbid"` pada kontrak
internal dan keputusan agent agar field tak dikenal terdeteksi.

Gunakan **pydantic-settings** `BaseSettings` untuk konfigurasi runtime, dengan
nested Pydantic models untuk exchange, analysis, risk, execution dan storage.
Urutan prioritas ditetapkan eksplisit: parameter CLI yang diberikan > environment
variables > `.env` > file TOML yang dipilih > default kode. Field konfigurasi
biasa memakai prefix `TRADING_` dan nested delimiter `__`; nama key pada
`.env.example` menjadi alias eksplisit untuk secret dan konfigurasi LLM.
Nilai kosong tidak boleh menggantikan field wajib dengan konfigurasi valid semu.
Gunakan `SecretStr` untuk kredensial dan jangan serialisasikan secret ke journal.
Settings divalidasi sekali saat startup; environment exchange hanya `demo` pada
MVP. Uji prioritas sumber agar hasil konfigurasi dapat diprediksi.

Aturan import: domain tidak mengimpor Agno/CCXT; risk hanya bergantung pada domain
dan konfigurasi; exchange tidak memanggil agent; agent tidak memanggil execution.
Orchestrator menyambungkan modul melalui interface agar fake exchange dan model
dapat digunakan untuk failure testing tanpa order sungguhan.
