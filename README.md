# Prop Firm 條款異動雷達 (`pfd-rule-watch`)

由 **Propfirms Drama**（[propfirmsdrama.com/rule-watch/](https://propfirmsdrama.com/rule-watch/)）維護的開源雲端監控倉。

每天香港時間 **07:00** 由 **GitHub Actions** 全自動巡檢各主流 Prop Firm 的官方條款（Terms of Service）、Help Center 規則、禁止行為（Prohibited Activities）、出金政策與受限地區頁，將純文字快照存於本倉 `snapshots/`，並自動比對字眼增刪，產出結構化資料 [`data/rule-watch.json`](data/rule-watch.json) 供主站前台即時呈現。

## 核心設計原則

- **零本機電腦依賴**：全程於 GitHub Actions 雲端執行，並以 Git Commit 永久留存原文變動紀錄，任何人皆可追溯查核。
- **反誤報與誠實呈現**：如遇官方頁面 Cloudflare／WAF 阻擋（403／驗證頁）或短暫連線異常，系統將誠實標記為 `blocked`／`error`，**絕不覆寫前次基準快照，也絕不誤報為條款刪除**。
- **降噪與範疇標記**：自動剔除頁尾版權年份、動態「Updated X days ago」、側欄相關文章等雜訊，並依原文關鍵字自動標記涉及範疇（出金規則、獲利上限、禁止行為、受限地區、回撤風控、協議條款等）。
- **中性監控**：不附帶推廣結帳連結，非合作平台亦同等監控。重大條款經人工編輯覆核後會再同步收錄至 [規則變更紀錄](https://propfirmsdrama.com/rule-changes/)。

## 可選通知與 AI 初篩（GitHub Repository Secrets）

在 GitHub Repo 的 **Settings → Secrets and variables → Actions** 中按需加入以下 Secrets 即可啟用（未設定時會自動跳過，不影響每日掃描）：

| Secret 名稱 | 用途 |
|---|---|
| `TELEGRAM_BOT_TOKEN` | 偵測到實質改字眼時推送 Telegram 通知 |
| `TELEGRAM_CHAT_ID` | 接收通知的 Telegram Chat ID |
| `GEMINI_API_KEY`（或 `OPENAI_API_KEY`） | 可選：為每次原文 Diff 自動附加 1–2 句香港書面繁中初篩摘要 |

## 檔案結構

- `watchlist.json` — 監控中的 Prop Firm 官方條款與規則清單
- `snapshots/` — 各頁面最新去噪純文字快照與 `index.json`（Git Commit 歷史即版本證據）
- `data/rule-watch.json` — 主站 `/rule-watch/` 透過 jsDelivr CDN / SSR 讀取的公開資料檔
- `data/events.json` — 滾動留存之歷史原文 Diff 事件庫
- `reports/latest.md` — 最近一次巡檢報告
- `scripts/scan_rules.py` — 多層抓取（`curl_cffi` + Zendesk API + Markdown + Playwright fallback）與 Diff 引擎
- `.github/workflows/daily-rule-watch.yml` — 每日 07:00 HKT 雲端排程

> 免責聲明：本專案僅自動擷取並對照各平台公開網頁之文字差異，作教育與資訊追蹤用途，不構成任何投資或法律建議；一切條款以各機構官方最新原文為準。
