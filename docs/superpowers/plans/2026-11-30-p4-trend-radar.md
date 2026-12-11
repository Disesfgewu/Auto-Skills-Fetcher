# P4 趨勢雷達：實作計畫

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal：** 自動找出 GitHub 上當紅、上升中、新被收錄的 SKILL.md skills，每一筆都附上可查證的理由，並送進既有的安全掃描、評分與 registry 流程。

**Architecture：** 新增套件 `src/auto_skills_fetcher/trends/`：
- `store.py`：SQLite 資料表，與 registry 共用同一個 db 檔。
- `signals.py`：純計算。
- `sources.py`：S1–S6 各一個 adapter，HTTP 函式由外部注入。
- `budget.py`：速率預算控制。
- `radar.py`：串接以上模組並產生說明文字。

CLI、API、前端在最後一個 Task 才接上。

**Tech Stack：** Python 標準函式庫 `urllib`，沿用 `crawler.GitHubCrawler` 的 token 與 ETag 機制；token 依序讀取 `GITHUB_TOKEN`，沒有時用 `gh auth token`。

**Spec：** `docs/superpowers/specs/2026-11-30-skills-over-mcp-console-design.md` §8

## Global Constraints

- 每個 HTTP 呼叫都要經過 `Budget.spend(kind)`。`kind` 的值為 `core`、`search`、`code_search`、`graphql`、`external`。預算不足時 adapter 停止並回傳已取得的部分，**不可以 sleep 超過 60 秒**。
- 所有 adapter 的 HTTP 函式都是注入的：`http_get(url, headers) -> (status, headers, body_bytes)`。測試只用假資料，不連網。
- 估計值一律帶 `estimated: true`，說明文字中要寫出「估計」。
- 範圍只限 SKILL.md skills，不收 MCP server 或 Cursor rules。

## Review Focus

1. repo 只有一筆快照（冷啟動）→ star 差值為 None，改用 fork 估算，並標成估計；不能把差值當成 0。
2. 搜尋結果超過 1000 筆 → 依 created 日期再細分，直到每一段都少於 1000 筆，最多細分 6 層。
3. repo 已被刪除或改名（404 或 301）→ 跳過並記錄，不中斷整次掃描。
4. awesome list README 中同一個 repo 出現多次，或連結格式不同（尾端 `/`、`.git`、`/tree/main/...`）→ 正規化成 `owner/name` 後再去重。
5. 同群樣本數少於 5 → 不計算 z-score，改用全體樣本，避免除以 0。

---

### Task T1：資料表與訊號計算（`store.py`、`signals.py`）

**Interfaces（Produces）：**
- `TrendStore(db_path)`，方法：
  - `record_snapshot(repo, stars, forks, watchers, open_issues, pushed_at, ts=None)`
  - `snapshots(repo) -> list[Snapshot]`
  - `upsert_score(TrendScore)`
  - `top(label: str | None, limit: int) -> list[TrendScore]`
  - `record_list_membership(list_repo, repo, first_seen)`
  - `lists_for(repo) -> list[(list_repo, first_seen)]`
  - 資料表：`trend_snapshots`、`trend_scores`、`trend_list_membership`。
- `Snapshot(repo, ts: datetime, stars, forks, watchers, open_issues, pushed_at)`
- `delta(snaps, field, days) -> float | None`：用最接近 `now - days` 的快照做線性內插；沒有那麼早的快照就回傳 None。
- `fork_window_counts(fork_created_ats: list[datetime], now) -> {"d7": int, "d30": int}`
- `estimate_star_delta(forks_d: int, stars: int, forks: int) -> float`
- `RepoSignals` dataclass，欄位：`repo, age_days, stars, forks, stars_d7, stars_d30, stars_estimated: bool, forks_d7, forks_d30, commits_4w, hn_points, lists_count, newly_listed: bool, skill_last_commit_days: dict[str, int]`
- `cohort(age_days) -> "new"|"young"|"mature"`，三組分別是 ≤30 天、≤180 天、>180 天。
- `hot_score(s) -> float`：`1.0*log1p(stars_d7) + 0.6*log1p(forks_d7) + 0.3*log1p(commits_4w) + 0.4*log1p(hn_points)`
- `rising_scores(signals: list[RepoSignals]) -> dict[repo, float]`：
  - 加速度 `a = (stars_d7/7) / max(stars_d30/30, 0.1)`。
  - 在同一群組內，分別對 `log1p(stars_d7)` 和 `log(a)` 算 z-score 後相加；群組樣本少於 5 時改用全體。
- `suspicious(s, cohort_ratios) -> str | None`：
  - stars/forks 比例 > 同群第 99 百分位 → 回傳理由。
  - `stars_d7` > 200 且 `forks_d7 == 0` 且 `commits_4w == 0` → 回傳理由。
- `TrendScore(repo, hot, rising, labels: list[str], reason: str, evidence: dict, estimated: bool, scanned_at)`
- `label_and_explain(signals, hot, rising, hot_cut, rising_cut) -> TrendScore`：說明文字用繁體中文，含數字，例如「7 天 +420 stars（估計），是 30 天平均的 3.1 倍；新被 2 份 awesome list 收錄」。

- [ ] 先寫會失敗的測試（`tests/test_trends_signals.py`）：
  - `test_delta_none_on_cold_start_and_interpolates`
  - `test_fork_window_counts`
  - `test_rising_prefers_accelerating_young_repo_over_big_old_repo`：老 repo 有 10 萬 stars、7 天 +300、30 天 +1500；新 repo 有 800 stars、7 天 +500、30 天 +600。新 repo 的 rising 必須比較高。
  - `test_small_cohort_falls_back_to_global`
  - `test_suspicious_star_burst_without_activity`
  - `test_reason_marks_estimated`
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task T2：來源 adapter 與預算（`sources.py`、`budget.py`）

**Interfaces（Produces）：**
- `Budget(limits: dict[str, int])`，方法：
  - `spend(kind) -> bool`
  - `remaining(kind)`
  - `from_github(http_get, token) -> Budget`：讀取 `/rate_limit`。
- `RepoCandidate(repo: str, source: str, meta: dict)`
- 各 adapter 的介面皆為 `(http_get, budget, *, now, **cfg) -> list[RepoCandidate]`：
  - `topic_search(topics, days, min_stars)`：依 created 日期切分，處理超過 1000 筆的情況。
  - `keyword_search(queries)`
  - `code_search_skill_md(size_partitions)`
  - `awesome_list_diff(list_repos, days)`：meta 含 `newly_added: bool`、`list_repo`。
  - `marketplace_search()`
  - `hn_search(days)`：meta 含 `points`、`hn_url`。
- `normalize_repo(url_or_slug) -> str | None`
- `fetch_repo_signals_raw(http_get, budget, repo) -> dict`，回傳：
  - `repos/{r}` 的 stars、forks、watchers、issues、created、pushed
  - `forks?sort=newest` 分頁取到 30 天前為止、最多 5 頁，取得 `fork_created_ats`
  - `stats/participation` 最近 4 週的 commit 數；GitHub 回傳 202 時視為 None
- `skill_paths_last_commit(http_get, budget, repo, paths) -> dict[path, days]`：呼叫 `commits?path=&per_page=1`。
- `default_http_get(token)`：用 urllib 實作，帶 token、User-Agent `skillpack`，以及 ETag 快取。User-Agent 不得包含使用者資訊。

- [ ] 先寫會失敗的測試（`tests/test_trends_sources.py`），用假的 `http_get` 依 URL 回傳固定資料：
  - `test_topic_search_splits_when_over_1000`
  - `test_awesome_diff_finds_newly_added_and_normalizes`
  - `test_hn_extracts_github_repos_with_points`
  - `test_budget_exhaustion_returns_partial`
  - `test_repo_404_skipped`
  - `test_fork_pagination_stops_at_30_days`
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task T3：雷達整合、CLI、API、前端頁、排程

**依賴：** T1、T2，以及 P2-1 的 `ui_server`。

- `radar.scan(db_path, sources_cfg, *, http_get, budget, top_n=40) -> list[TrendScore]`：
  1. 從各來源收集候選並去重。
  2. 對每個 repo 呼叫 `fetch_repo_signals_raw`，並記錄快照。
  3. 計算訊號。
  4. 計算分數與標籤。
  5. 前 `top_n` 名執行 `discover_skills_in_repo`、`fetch_skill_bundle`、`scan_skill_security`、`parse_skill_md`、`evaluate_skill`，再 `upsert_skill`；這段流程從 `_cmd_discover` 抽出，成為共用函式 `ingest_repo_skills(...)`。
  6. 對入選的 repo 查詢 skill 層級的最後 commit 日期。
  7. 寫入 `trend_scores`。
- CLI：
  - `skillpack trends scan [--top-n 40] [--days 30] [--json]`
  - `skillpack trends top [--label hot|rising|new|suspicious] [--limit 20] [--json]`
  - `skillpack trends schedule --daily`：macOS 寫入 `~/Library/LaunchAgents/com.skillpack.trends.plist`，並先印出內容等使用者確認；加 `--yes` 才載入。
  - `skillpack trends backtest --days 14`：快照不足時回報「資料不足，需 N 天」。
- API：
  - `GET /api/trends?label=&limit=`
  - `POST /api/trends/scan`：背景執行，回傳 job。
- 前端：新增「趨勢雷達」頁，提供標籤分頁、排行表（含理由、數字、連結、⚠️ 標記），以及「加入 bundle」按鈕，走 plan → diff → apply。
- 實機驗證：用真的 `gh auth token` 執行一次 `trends scan --top-n 15`，貼出前 10 名的理由，並人工抽查 3 筆的連結與數字是否相符。

- [ ] 先寫會失敗的測試：
  - `tests/test_trends_radar.py`：用假的 http，確認 `scan` 會依序記錄快照、計算分數、ingest 前 N 名。
  - 用暫時的 HOME 測試 schedule 的 plist 內容。
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。
- [ ] 前端 build。
- [ ] 實機驗證。
