# CLAUDE.md — modul `agent/`

Lapisan analisis LLM: runner Agno sekali-jalan, validasi proposal, ranker
antar-kandidat. Modul ini TIDAK boleh menyentuh broker/exchange tulis; semua
akses data lewat tools read-only yang terikat snapshot.

## Alur inti (`analysis.py`)

1. `analyze_snapshot` — satu kali percakapan Agno dengan `EvidenceFirstChat`,
   tool calling dipaksa, timeout 60s, expiry 90s sejak cutoff candle.
2. `validate_proposal` — validasi `EntryDecision` (geometri LONG/SHORT/WAIT).
3. Koreksi — maksimal SATU kesempatan, hanya untuk error code
   `ValidationError`/`UNKNOWN_EVIDENCE`/`MISSING_TREND_EVIDENCE`/`EMA_COMPARISON_MISMATCH`.
4. Publish atomik ke DB hanya saat SUCCEEDED; run gagal/timeout menulis audit
   `analysis_runs` TANPA baris `decisions`.

## Konstanta versi (`factory.py`)

| Konstanta | Nilai |
|---|---|
| `PROMPT_VERSION` | `entry_v3` |
| `SCAN_VERSION` | `entry_scan_v3` |
| `REVIEW_VERSION` | `review_v4` |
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
  1 kandidat lolos → tanpa LLM (`ONLY_ELIGIBLE_CANDIDATE`).
- Tools (`tools.py`): hanya menerima snapshot schema 2/3; batas candle limit 1-100,
  history limit 1-20, `max_calls` dari setting.
- Review (`review.py`, `review_v4.md`): dipakai monitor execution untuk HOLD/CLOSE
  per penutupan 15m; hasil review tidak mengeksekusi order sendiri.
- `quiet_provider_logs()` mematikan logger Agno; jangan hapus.
