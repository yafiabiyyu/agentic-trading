# Bybit Demo Trading Agent

MVP agent pengambil keputusan trading untuk Bybit Demo USDT perpetual.
Agno menjalankan analisis dan keputusan. CCXT mengakses exchange dan pandas-ta
menghitung indikator. Risk engine dan execution engine menjalankan aturan tetap.

**[Pengamanan, backup, kill switch, health check dan watchdog Demo](docs/pengamanan-demo.md)**

[Panduan lengkap penggunaan, flow agent, ranking, dan penanganan error](docs/panduan-agent.md)

[Eksperimen holdout, forward, pembanding EMA200 dan refleksi transaksi](docs/eksperimen-forward.md)

**[Mulai dari pemindaian pasar dan streaming beberapa pair](docs/operasi-demo.md#streaming-beberapa-pair)**

```powershell
uv run --locked bybit-agent watch --top 5
```

`watch` memilih kandidat otomatis dan menampilkan harga lewat WebSocket publik.
Tambahkan `--analyze` untuk meminta keputusan Agno setiap kali candle 15m ditutup.
Keduanya berjalan sampai Ctrl+C dan tidak mengirim order.

[Contoh membuka dan memantau posisi ZEC di Bybit Demo](docs/entry-demo.md)

[Panduan Cross, perhitungan leverage, paper trading dan eksekusi Demo](docs/operasi-demo.md)

Analisis manual, scanner, scheduler, simulator dan laporan tersedia. Eksekusi
Bybit Demo memerlukan aktivasi eksplisit. Agent hanya menerima tools baca.
`analyze-once` hanya menghasilkan analisis. `run-demo` dapat mengirim order
setelah keputusan LONG atau SHORT lolos validasi dan pemeriksaan risiko.

- [Arsitektur, flow, dan kontrak](docs/architecture.md) — rancangan target, bukan deskripsi implementasi
- [Struktur project dan tanggung jawab modul](docs/project-structure.md)
- [Tahapan implementasi dan kriteria penerimaan](docs/implementation-plan.md)
- [Storage candle dan kontrak tools read-only](docs/read-only-tools.md)
- [Analisis Agno dengan OpenAI Like melalui OmniRoute](docs/agent-analysis.md)
- **[Seluruh flow implementasi dan diagram Archify](docs/current-flows.md)** — acuan perilaku aktual
- [Entry point, pemanggilan fungsi dan panduan modifikasi](docs/code-navigation.md)
- [Debug manual dengan VS Code](docs/debugging.md)
- [Langkah tindak lanjut](NEXT_STEPS.md)

Keputusan awal: Python 3.12, uv sebagai package manager, Pydantic v2 untuk kontrak
data, pydantic-settings untuk konfigurasi, satu proses async, SQLite, satu agent dengan konteks
entry dan review posisi, BTC/USDT:USDT, analisis 15m dengan konteks 1h dan 4h.
Seluruh parameter merupakan default eksperimen demo yang dapat ditinjau ulang.

## Menjalankan

```powershell
uv sync --locked
uv run bybit-agent diagnose --config configs/demo.example.toml
uv run bybit-agent snapshot --config configs/demo.example.toml
uv run pytest
```

`diagnose` memeriksa market USDT perpetual melalui public mainnet tanpa key.
`snapshot` mengambil candle closed 15m/1h/4h, menghitung EMA20/200, RSI14,
ATR14, dan menyimpan JSON bertipe serta hash ke SQLite. Proyek lama tetap menggunakan `data/demo.sqlite3` bila tersedia. Instalasi baru memakai `~/.bybit-demo-agent/demo.sqlite3`.
Setiap timeframe mengambil 500 candle closed untuk warm-up EMA200. Output `trend`
memuat posisi harga terhadap EMA200, jarak dalam persen, perubahan EMA200 selama
10 candle, dan jumlah persilangan harga pada 20 transisi terakhir. Ini konteks
analisis, bukan sinyal entry otomatis. Payload snapshot memakai schema versi 3;
snapshot lama tetap tersimpan dengan versi sebelumnya.
Snapshot publik tidak memerlukan key dan tidak memeriksa kesiapan akun.

Untuk pemeriksaan private read-only, salin `.env.example` menjadi `.env` jika
belum ada, lalu isi `BYBIT_DEMO_API_KEY` dan `BYBIT_DEMO_API_SECRET` dengan key
akun Demo Trading. Jangan bagikan key melalui chat atau commit `.env`.

```powershell
uv run bybit-agent diagnose --config configs/demo.example.toml --account
```

`snapshot --account` juga dapat membekukan kondisi akun untuk tools agent.

CLI melaporkan saldo USDT, jumlah posisi/order, margin mode, position mode bila
tersedia dan leverage. Tidak ada perubahan leverage, margin mode atau posisi.
Mode yang tidak terbukti ditandai `unverified`. Jalur analisis memakai GET.
Jalur Demo terpisah dapat mengatur leverage dan mengelola order.
Kegagalan baca menampilkan jenis error dan, bila tersedia, endpoint serta
kode respons tanpa parameter atau detail autentikasi.

Konfigurasi: CLI `--symbol` > environment `TRADING_EXCHANGE__SYMBOL` > `.env`
> TOML terpilih > default. Secret menggunakan alias pada `.env.example`.
File TOML harus dipilih eksplisit melalui `--config`. Database memakai sqlite3 bawaan Python dan `user_version=5`. Tabel
candle di-upsert, sementara snapshot analisis tetap disimpan utuh. Koleksi
berikutnya mengambil candle terbaru dengan overlap jika cache sudah lengkap.
Tools read-only terhubung ke Agno dengan output Pydantic dan audit
analysis_runs. Ikuti [panduan OpenAI Like dan OmniRoute](docs/agent-analysis.md) untuk mengisi
konfigurasi LLM di `.env`. Jalankan `uv run bybit-agent analyze-once --symbol "ZEC/USDT:USDT"`
untuk menganalisis ZEC tanpa mengirim order.

Gunakan `run-demo --scan --dry-run` untuk menguji [Opportunity Ranking](docs/operasi-demo.md#opportunity-ranking-di-run-demo)
tanpa mengirim order. Scan otomatis secara default mengecualikan BTC, ETH dan SOL.
Bot menyiapkan bukti dari empat tool untuk setiap kandidat. Agent memberi keputusan
LONG, SHORT atau WAIT. Jika beberapa rencana lolos risiko, agent `ranking_v1`
mengurutkannya dan dapat memilih satu pair atau WAIT. Hasil preview tersimpan di SQLite.
Eksekusi memerlukan `demo_enabled` dan `--confirm-demo`. Opsi `--dry-run` dan
`--confirm-demo` tidak bisa digabung.

## Analisis dan operasi

```powershell
uv run bybit-agent size --symbol "ZEC/USDT:USDT" --capital 1000 --entry 600 --stop 594 --target 620
uv run bybit-agent scan
uv run bybit-agent diagnose --llm
uv run bybit-agent watch --top 5 --seconds 30
uv run bybit-agent history --limit 10
uv run bybit-agent schedule --scan --paper
uv run bybit-agent run-demo --scan --dry-run
uv run bybit-agent evaluate
uv run bybit-agent report
uv run bybit-agent preflight --symbol "ZEC/USDT:USDT"
```

Laporan simulasi memakai keputusan yang sudah terbit. Lihat [panduan lengkap](docs/operasi-demo.md)
untuk asumsi, parameter biaya, batasan dan langkah rekonsiliasi.

```mermaid
flowchart TD
    subgraph CLI["cli.py (bybit-agent)"]
        D[diagnose]
        S[snapshot]
        A[analyze-once]
    end
    CFG[config.py Settings<br/>CLI > env > .env > TOML > default] --> CLI
    CLI --> R[exchange/bybit_ccxt.py<br/>BybitReader + ReadOnlyBybit allowlist]
    R -->|public GET| PUB[api.bybit.com mainnet]
    R -->|private GET| DEMO[api-demo.bybit.com demo]
    S --> COL[market/snapshots.py<br/>collect_snapshot / closed_frame<br/>EMA20/200 RSI14 ATR14]
    COL --> DB[(storage/database.py SQLite v5<br/>candles, market_snapshots,<br/>decisions, analysis_runs, events)]
    A --> RUN[agent/analysis.py<br/>analyze_snapshot]
    RUN --> TOOLS[agent/tools.py SnapshotTools<br/>snapshot tools, evidence_id]
    TOOLS --> DB
    RUN --> AG[agent/factory.py Agno Agent<br/>EvidenceFirstChat + entry_v3.md]
    AG -->|Chat Completions| LLM[OmniRoute gateway<br/>OpenAI-compatible]
    RUN -->|EntryDecision valid| DB
    SCAN[scan] --> SCH[schedule / run-demo]
    EXP[experiment-init] --> DB
    DB --> EXPR[experiment-report]
    SCH -->|--experiment| DB
    SCAN --> WATCH[watch / WebSocket publik multi-pair]
    WATCH -->|--analyze dan candle 15m ditutup| COL
    SCH --> COL
    COL --> RUN
    SCH -->|run-demo --scan| RC[ranked_cycle: shortlist paralel<br/>→ opportunities.choose]
    RC --> RANK[agent/ranking.py<br/>ranking_v1, tanpa broker]
    RC -->|pemenang| RISK
    DB --> HIST[history / SQLite read-only<br/>tabel events]
    DB --> PAPER[evaluate] --> REPORT[report]
    RUN -->|run-demo| RISK[risk engine + sizing]
    RISK -->|disetujui| EXEC[Demo broker + monitor]
    EXEC -->|private REST| DEMO
    EXEC --> REVIEW[execution/monitor<br/>agent/review HOLD / CLOSE]
    EXEC -->|ledger CLOSED| DB
    DB --> REF[reflect / opini LLM opsional]
    REVIEW -->|reduce-only| EXEC
    REC[reconcile] --> REVIEW
    RUN -.->|gagal/timeout| AUD[audit analysis_runs<br/>tanpa keputusan]
```

## Struktur direktori

Peta singkat; detail tanggung jawab modul di `docs/project-structure.md` dan
peta tugas-modifikasi di `CLAUDE.md`.

```
src/bybit_agent/
├── cli.py            # main dan dispatch ke commands.py
├── scheduler.py      # event candle, deduplikasi dan loop
├── watch.py          # pemindaian ulang, pemantauan harga dan antrean Agno
├── opportunities.py  # pemilihan pemenang ranking antar-kandidat
├── diagnostics.py    # sanitasi pesan error ke CLI
├── config.py         # pydantic-settings, prioritas sumber, validasi LLM URL
├── domain/models.py  # Candle, Frame, TrendContext, Snapshot (schema v3)
├── exchange/         # reader CCXT dan broker khusus Demo
├── market/           # koleksi candle closed, indikator, trend
├── storage/          # SQLite: migrasi, upsert candle, snapshot immutable, audit
├── agent/            # Agno, tools baca, validasi angka, entry_v3, entry_scan_v3, review_v4, ranking_v1
├── risk/             # kalkulator dan sizing kontrak linear
├── execution/        # intent, proteksi, close dan rekonsiliasi
└── evaluation/       # replay, simulasi dan laporan
tests/                # unit (kontrak) + integration (HTTP mock Agno, storage/tools)
configs/              # demo.example.toml
docs/                 # dokumentasi lengkap (bahasa Indonesia)
.env.example          # template secret; .env asli tidak pernah di-commit
```
