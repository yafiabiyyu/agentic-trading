# Struktur project

Fondasi tahap 1 sudah dibuat: pyproject/uv.lock, config.py, cli.py,
domain/models.py, exchange/bybit_ccxt.py, market/snapshots.py dan
storage/database.py beserta tes. `agent/tools.py` juga sudah tersedia dengan
kontrak Pydantic dan lima callable read-only; storage sekarang mencakup migrasi,
cache candle, snapshot immutable dan jurnal ringkasan keputusan. Integrasi Agno
tersedia di agent/factory.py, agent/schemas.py, agent/facts.py, agent/analysis.py dan prompt entry_v3.md.
Untuk modul operasional yang sudah tersedia, lihat [navigasi kode](code-navigation.md)
dan [panduan operasi](operasi-demo.md).

> **CATATAN:** Pohon di bawah adalah rancangan awal tahap 1, BUKAN struktur kode
> saat ini. Banyak entri (mis. `orchestrator.py`, `domain/events.py`,
> `risk/validation.py`) belum ada; struktur aktual terimplementasi ada di
> `src/bybit_agent/` dan terpetakan di `docs/code-navigation.md` serta `CLAUDE.md`.

```text
trading-agent/
├── README.md
├── .gitignore
├── .env.example
├── .python-version               # Python 3.12
├── pyproject.toml                # metadata, dependencies, dev group
├── uv.lock                       # lockfile yang di-commit
├── docs/
│   ├── architecture.md
│   ├── project-structure.md
│   └── implementation-plan.md
├── configs/
│   └── demo.example.toml
├── src/bybit_agent/
│   ├── __init__.py
│   ├── cli.py                    # run-demo, analyze-once, reconcile, report
│   ├── config.py                 # pydantic-settings BaseSettings
│   ├── orchestrator.py           # event loop, locks, budgets, lifecycle
│   ├── domain/
│   │   ├── models.py             # Pydantic v2 BaseModel, Decimal
│   │   └── events.py             # typed events dan state transitions
│   ├── exchange/
│   │   ├── port.py               # interface exchange untuk fake/demo adapter
│   │   ├── bybit_ccxt.py         # routing demo, mapping native/unified
│   │   └── reconciliation.py     # positions/orders/fills, startup recovery
│   ├── market/
│   │   ├── snapshots.py          # closed candles, cutoff, timestamps
│   │   └── indicators.py         # pure pandas-ta calculations, warm-up
│   ├── agent/
│   │   ├── factory.py            # Agno agent dan provider configuration
│   │   ├── analysis.py           # bounded run, evidence validation, audit
│   │   ├── facts.py              # perbandingan close terhadap EMA20 dan EMA200
│   │   ├── review.py             # validasi ulang tesis posisi
│   │   ├── tools.py              # callable tools dan kontrak Pydantic output
│   │   ├── schemas.py            # EntryDecision / PositionReview
│   │   └── prompts/
│   │       ├── entry_v1.md
│   │       ├── entry_v2.md
│   │       ├── entry_v3.md       # prompt entry aktif
│   │       ├── review_v1.md
│   │       └── review_v2.md      # prompt review aktif
│   ├── risk/
│   │   ├── validation.py         # policy verdict dan reason codes
│   │   └── sizing.py             # contract sizing, fee/slippage budget
│   ├── execution/
│   │   ├── engine.py             # durable intents, idempotency, retries
│   │   └── protection.py         # stop/target verification, emergency close
│   ├── storage/
│   │   ├── database.py           # SQLite transactions dan migrations
│   │   ├── repositories.py
│   │   └── migrations/
│   └── evaluation/
│       ├── metrics.py            # deterministic trade/portfolio metrics
│       ├── replay.py             # cutoff-bound tools dan fill assumptions
│       └── reflection.py         # agent review, versioned proposals
├── tests/
│   ├── unit/                     # risk math, schemas, candles, metrics
│   ├── integration/              # SQLite + fake exchange/LLM scenarios
│   └── demo/                     # opt-in authenticated demo contract tests
└── data/                         # ignored runtime DB/snapshots/reports
```

Dependency plan: agno, ccxt, pandas, pandas-ta, pydantic, pydantic-settings,
SQLAlchemy/Alembic untuk SQLite dan migration, SDK provider LLM terpilih;
pytest/pytest-asyncio untuk development. CLI awal dapat memakai argparse.
`pyproject.toml` dan `uv.lock` sudah memuat Agno serta SDK OpenAI untuk
OmniRoute/OpenAI-compatible chat endpoints.
SQLite tahap 1 memakai sqlite3 bawaan dengan migrasi versi eksplisit.
Tidak memerlukan Redis, Celery, vector DB, frontend, atau
multi-agent framework tambahan untuk MVP.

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
