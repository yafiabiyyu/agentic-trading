# Panduan modifikasi: entry point dan pemanggilan fungsi

Untuk fitur baru, mulai di `commands.parse_args()` dan `commands.dispatch()`.
Peta Archify lama menggambarkan tiga perintah awal. Lihat [panduan operasi](operasi-demo.md).

| Alur | Fungsi utama |
|---|---|
| size | commands.preview → market.universe.instrument → risk.engine.size → risk.calculator.calculate |
| scan | market.universe.scan → rank |
| diagnose --llm | cli.main → agent.probe.probe_llm → Agno Agent.arun |
| run-demo --scan | scheduler.schedule → cycle → ranked_cycle → analyze_shortlist → opportunities.choose → execute |
| Analisis scan | analyze_shortlist → candle_snapshot → analyze_candle → analyze_snapshot(prefetch=True) |
| Ranking proposal | opportunities.choose → screen → check_entry → rank_opportunities bila beberapa kandidat lolos |
| watch | watch.watch → refresh → market.universe.scan → Watchlist.select, lalu exchange.public_stream.stream → consume → Watchlist.update |
| watch --analyze | watch.analyze_closes → scheduler.entry_event → analyze_candle → collect_snapshot → analyze_snapshot |
| history | storage.operations.history membuka SQLite dengan mode baca |
| schedule, run-demo | scheduler.schedule → cycle → entry_event → analyze_candle → collect_snapshot → analyze_snapshot |
| evaluate, report | evaluation.replay.replay → evaluation.simulator.simulate → risk.engine.assess, kemudian report |
| experiment-init | evaluation.experiment.register → fingerprint → SQLite experiments |
| run-demo --experiment | scheduler.schedule → phase → validate_cycle → cycle → ranked_cycle |
| experiment-report | evaluation.forward.experiment_report → period_data → paired_replay → assessment |
| reflect | evaluation.quality.post_trade → trade_facts → agent.reflection.reflect bila diminta |
| preflight | execution.engine.preflight → exchange.demo.DemoReader.account_quote |
| Demo | execution.engine.submit_entry → exchange.demo.DemoBroker → execution.monitor.monitor → reconcile |
| Review posisi | agent.review.review_position → agent.factory.build_agent(review=True) → PositionReview |

**[Buka peta fungsi interaktif Archify](../.archify/tree-code-navigation-20261217-153541/peta-kode.html)**.
Diagram fokus pada jalur `analyze-once`; panah menunjukkan pemanggilan atau
registrasi, bukan urutan waktu. Klik node untuk detail fungsi dan file sumber.
Cabang CLI lainnya serta helper dijelaskan di bawah.

Peta ditinjau dari file lokal pada 17 Desember 2026, menggunakan Archify 3.3.5.
Diagram dibuat sebelum commit Git awal. Hash sumber dan rentang simbol ada di
[manifest sumber](../.archify/tree-code-navigation-20261217-153541/source-manifest.json).
Nama folder artefak historis diawali `tree-`; hasil akhirnya adalah diagram
architecture untuk membedakan pemanggilan fungsi dari hierarki folder.

## Mulai membaca dari mana?

Entry point terdaftar pada `[project.scripts]` di [pyproject.toml](../pyproject.toml):

```text
bybit-agent = "bybit_agent.cli:main"
```

`uv run bybit-agent ...` menjalankan [cli.main()](../src/bybit_agent/cli.py)
di baris 13. File yang sama juga menyediakan `if __name__ == "__main__": main()`.
Scheduler berjalan di terminal ketika dipanggil.

## Urutan kontrol dalam main()

1. `argparse` membuat parser, membaca command/flags, dan memvalidasi kombinasi
   `--snapshot-id` dengan `--symbol`/`--account`.
2. `load_settings()` membuat Settings/FileSettings melalui pydantic-settings.
3. Jika `--account`, cek keberadaan key demo lokal.
4. Pilih salah satu cabang command berikut.
5. Cetak hasil sebagai JSON; ValueError, ValidationError atau CCXT error menjadi
   output error yang disanitasi dan exit code 1.

| Cabang | Fungsi aplikasi yang dipanggil oleh CLI |
|---|---|
| diagnose | BybitReader(settings), reader.market(), reader.account() hanya jika --account |
| snapshot | BybitReader(settings), reader.market(), collect_snapshot(...), save_snapshot(...) |
| analyze-once | validate_llm_settings(...), koleksi/simpan baru jika ID tidak diberikan, asyncio.run(analyze_snapshot(...)) |

Dengan `--snapshot-id`, jalur analisis melewati BybitReader, market, collector,
dan penyimpanan snapshot baru. Validasi kesegaran tetap berlaku pada runner.

## Rantai koleksi data

Pemanggil `collect_snapshot()` adalah CLI. Di dalam collector:

```text
collect_snapshot(reader, database_path, include_account)
├─ reader.client.fetch_time()
├─ untuk setiap timeframe 15m / 1h / 4h:
│  ├─ storage.load_candles(...)
│  │  └─ database(...) → SELECT cache
│  ├─ reader.client.fetch_ohlcv(...)
│  └─ closed_frame(rows, timeframe, cutoff)
│     ├─ Candle.model_validate(...) + validasi gap/freshness
│     ├─ ta.ema(...), ta.rsi(...), ta.atr(...)
│     └─ Frame(..., TrendContext(...))
├─ reader.account() hanya jika include_account
└─ return Snapshot(...)
```

Sesudah collector mengembalikan Snapshot, **CLI**, bukan collector, memanggil
`save_snapshot()`. Fungsi storage ini membuka `database()`, memasukkan payload
snapshot immutable dan memanggil `_upsert_candles()` dalam transaksi yang sama.

Semua request CCXT melewati override `ReadOnlyBybit.sign()` untuk pembatasan
method, endpoint dan host. Override itu dipanggil internal CCXT; collector tidak
memanggil `sign()` secara langsung.

## Rantai analisis

Pemanggil `analyze_snapshot()` adalah CLI melalui `asyncio.run()`.

```text
analyze_snapshot(settings, snapshot_id)
├─ validate_llm_settings(...)
├─ load_snapshot(...) + cek cutoff/expiry/frames
├─ SnapshotTools(...)
│  ├─ load_snapshot(...) → deep copy
│  └─ recent_decisions(...) → freeze history <= cutoff
├─ start_analysis_run(...) → INSERT RUNNING
├─ build_agent(settings, tools)
│  ├─ validate_llm_settings(...)
│  ├─ EvidenceFirstChat(...) → SDK OpenAI-compatible
│  ├─ prompt_text() → baca entry_v3.md
│  ├─ tools.as_agno_tools() → lima wrapper JSON
│  └─ Agent(..., output_schema=EntryDecision)
├─ maksimal dua attempt, berbagi deadline:
│  ├─ asyncio.wait_for(agent.arun(...))
│  │  ├─ framework → EvidenceFirstChat.get_request_params(...)
│  │  ├─ framework → request OmniRoute
│  │  └─ framework → wrapper tools pilihan model
│  ├─ validate_proposal(output, tools)
│  │  ├─ required tools + timeframe
│  │  ├─ EntryDecision.model_validate* → EntryDecision.plan()
│  │  └─ bukti tren dan ema_checks sesuai MarketFacts dari snapshot
│  └─ jika repairable pertama: validation_details(...) + kirim koreksi
├─ cek expiry lagi + buat metadata keputusan
└─ finish_analysis_run(...)
   └─ database(...) → final audit + keputusan sukses secara atomik
```

`agent_factory` di runner default-nya `build_agent`; injection digunakan tes.
`get_request_params()` merupakan callback model framework. Model memilih tool
secara dinamis; tidak semua tools dipanggil setiap run. Wrapper dari
`as_agno_tools()` memanggil metode tool lalu menserialisasikan dict menjadi JSON.
Metode tool memanggil `_result()` untuk evidence ID, budget dan pencatatan hasil.

Koreksi berlaku untuk schema, referensi bukti dan perbandingan EMA setelah data
wajib tersedia. Required tools hilang, provider error dan timeout tidak dikoreksi
menjadi keputusan. `finish_analysis_run()` dipanggil untuk hasil sukses maupun
gagal yang sudah memasuki run; penolakan awal terjadi sebelum RUNNING dibuat.

## File mana yang diubah?

| Perubahan yang diinginkan | Mulai dari | Fungsi/kontrak terkait |
|---|---|---|
| Command/flag baru | [cli.py](../src/bybit_agent/cli.py) | main(), parsing dan dispatch |
| Default atau setting baru | [config.py](../src/bybit_agent/config.py) | BaseSettings dan nested settings; perbarui contoh TOML/env |
| Host/endpoint atau data akun Bybit | [exchange/bybit_ccxt.py](../src/bybit_agent/exchange/bybit_ccxt.py) | ReadOnlyBybit.sign(), BybitReader.market()/account() |
| Jumlah candle/timeframe/overlap | [market/snapshots.py](../src/bybit_agent/market/snapshots.py) | CLOSED_CANDLES, INTERVALS, collect_snapshot() |
| Tambah indikator/trend context | [market/snapshots.py](../src/bybit_agent/market/snapshots.py) | closed_frame(); sesuaikan Frame/TrendContext dan tool parameter metadata |
| Bentuk snapshot | [domain/models.py](../src/bybit_agent/domain/models.py) | Candle, Frame, TrendContext, Snapshot; pertimbangkan schema_version |
| Tool baru atau argumen tool | [agent/tools.py](../src/bybit_agent/agent/tools.py) | Kontrak Pydantic, metode, as_agno_tools(), tool_output_schemas() |
| Gaya analisis agent | [entry_v3.md](../src/bybit_agent/agent/prompts/entry_v3.md) | Buat versi prompt baru dan ubah PROMPT_VERSION/prompt_text pada factory |
| Perbandingan EMA | [facts.py](../src/bybit_agent/agent/facts.py) | MarketFacts.from_snapshot(), validate_proposal() dan aturan narasi di agent/schemas.py |
| Provider/model/format API | [agent/factory.py](../src/bybit_agent/agent/factory.py) | validate_llm_settings(), EvidenceFirstChat, build_agent() |
| Field keputusan atau aturan level harga | [agent/schemas.py](../src/bybit_agent/agent/schemas.py) | EntryDecision dan validator plan() |
| Timeout, grounding, koreksi, audit runner | [agent/analysis.py](../src/bybit_agent/agent/analysis.py) | analyze_snapshot(), validate_proposal(), validation_details() |
| Tabel/index atau cara penyimpanan | [storage/database.py](../src/bybit_agent/storage/database.py) | database() migration, save/load, upsert, finish_analysis_run() |

Perubahan lintas modul perlu menjaga kontrak yang sama. Contoh: indikator baru
memerlukan pembaruan output collector, parameter metadata tool, prompt jika
digunakan agent, dan tes perhitungan. Timeframe baru memerlukan pembaruan literal
konfigurasi/tools dan validasi required frames pada runner, bukan hanya INTERVALS.

## Tes yang relevan setelah modifikasi

| Area | Tes |
|---|---|
| Config, secret, transport read-only, candle/indikator | [test_foundation.py](../tests/unit/test_foundation.py) |
| Migrasi/upsert, snapshot immutable, incremental fetch, tools | [test_storage_tools.py](../tests/integration/test_storage_tools.py) |
| Protokol Agno/SDK, schema, grounding, timeout, koreksi | [test_analysis.py](../tests/integration/test_analysis.py) |

```powershell
uv run ruff check src tests
uv run pytest -q
```

Pengujian di atas memakai fake/mock, bukan eksekusi order. Perubahan yang
menyentuh provider atau CCXT juga memerlukan smoke test sesuai fitur yang berubah;
jangan menganggap mock membuktikan kompatibilitas route upstream atau exchange.
