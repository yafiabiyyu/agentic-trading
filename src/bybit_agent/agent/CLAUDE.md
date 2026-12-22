# CLAUDE.md — modul `agent/`

Lapisan analisis LLM: runner Agno sekali-jalan, validasi proposal, ranker
antar-kandidat. Modul ini TIDAK boleh menyentuh broker/exchange tulis; semua
akses data lewat tools read-only yang terikat snapshot.

## Alur inti (`analysis.py`)

1. `analyze_snapshot` — satu kali percakapan Agno dengan `EvidenceFirstChat`,
   tool calling dipaksa, timeout 60s, expiry 90s sejak cutoff candle.
2. `validate_proposal` — validasi `EntryDecision` (geometri LONG/SHORT/WAIT).
3. Koreksi — maksimal SATU kesempatan, hanya untuk error code
   `ValidationError`/`UNKNOWN_EVIDENCE`/`INCOMPLETE_EVIDENCE`/`ENTRY_QUOTE_MISMATCH`/
   `MISSING_TREND_EVIDENCE`/`EMA_COMPARISON_MISMATCH`. Ranking juga mendapat SATU
   koreksi dalam batas `schedule.ranking_timeout_seconds`.
4. Publish atomik ke DB hanya saat SUCCEEDED; run gagal/timeout menulis audit
   `analysis_runs` TANPA baris `decisions`.

## Konstanta versi (`factory.py`)

| Konstanta | Nilai |
|---|---|
| `PROMPT_VERSION` | `entry_v3` |
| `SCAN_VERSION` | `entry_scan_v4` |
| `REVIEW_VERSION` | `review_v5` |
| `RANKING_VERSION` | `ranking_v1` |

Prompt lama (`entry_v1.md`, `entry_v2.md`, `review_v1.md`) hash-nya sudah diaudit
ke DB — JANGAN diedit. Prompt baru = file versi baru + bump konstanta.

## Aturan

- Error code yang aman untuk dipublikasikan: `INVALID_OUTPUT`, `UNKNOWN_EVIDENCE`,
  `MISSING_TREND_EVIDENCE`, `EMA_COMPARISON_MISMATCH`, `RANKING_*`. Jangan bocorkan
  raw provider error, secret, atau raw input Pydantic.
- Ranking (`ranking.py`, prompt `ranking_v1.md`): hanya membandingkan proposal yang
  lolos `check_entry`; minimal 2 simbol unik; tidak punya akses exchange/broker;
  boleh menyebut sizing/order dalam narasi tapi TIDAK boleh mengeksekusi apa pun;
  1 kandidat lolos → tanpa LLM (`ONLY_ELIGIBLE_CANDIDATE`); output invalid mendapat
  1 koreksi dengan kandidat yang sama lalu gagal `INVALID_RANKING`.
- Retry (`retry.py`): `complete()` hanya mengulang kegagalan transien
  (TIMEOUT/CONNECTION/RATE_LIMIT/GATEWAY/UNAVAILABLE/GATEWAY_TIMEOUT atau HTTP
  408/409/425/429/5xx) maksimal `analysis.max_provider_retries` kali dengan jeda
  `analysis.provider_retry_delay_seconds * 2**attempt`; tidak pernah melebihi sisa
  anggaran waktu pemanggil. 4xx lain, 400 `response_format` native, dan error
  validasi tidak di-retry.
- Budget token (`budget.py` + `storage/operations.llm_usage`): `ensure_budget`
  menolak alur LLM baru (`AnalysisError`/`Review` gagal dengan kode
  `LLM_BUDGET_EXHAUSTED`) saat total token hari UTC ≥ `analysis.daily_token_budget`;
  `record_usage` menambah tabel `llm_usage` dan memicu alert saat batas terlewati.
  Token yang tidak dilaporkan provider tidak bisa dihitung.
- Tools (`tools.py`): hanya menerima snapshot schema 2/3; batas candle limit 1-100,
  history limit 1-20, `max_calls` dari setting.
- Review (`review.py`, `review_v5.md`): dipakai monitor execution untuk HOLD/CLOSE
  per penutupan 15m; hasil review tidak mengeksekusi order sendiri.
- `quiet_provider_logs()` mematikan logger Agno; jangan hapus.
