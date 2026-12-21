# Langkah Selanjutnya (NEXT STEPS)

Contoh TOML saat ini memakai Cross. Risk engine menghitung leverage dari rumus
XBTUSD dengan batas instrumen dan tier Bybit. Lihat [panduan operasi](docs/operasi-demo.md).

## 2. Putuskan nasib `.claude/settings.local.json` (keamanan)

Pola `.claude/*.local.json` sudah masuk `.gitignore`.

## 3. Inisialisasi Git repo (keputusan Anda)

Project belum merupakan repository Git (`git status` → fatal). Jika disengaja,
biarkan; jika tidak:

```powershell
git init
git add .   # pastikan .gitignore sudah mencakup .env, data/, dist/, .claude/settings.local.json
```

`CLAUDE.md` sengaja tidak memuat aturan commit sampai repo ada.

## 4. Konfirmasi gateway LLM lokal

`.env.example` memakai `LLM_BASE_URL=http://localhost:20128/v1`. Pastikan itu
memang gateway OmniRoute lokal yang benar-benar dipakai (bukan hanya contoh), dan
sesuaikan dokumentasi bila port/URL berubah.

## 5. Verifikasi operasional

Uji tulis Demo terkontrol untuk leverage, fill, proteksi dan close perlu
dilakukan sebelum eksperimen forward berjangka. Lihat [kriteria penerimaan](docs/implementation-plan.md).
