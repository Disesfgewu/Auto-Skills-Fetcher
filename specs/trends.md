---
feature: trends
paths:
  - src/auto_skills_fetcher/trends/**
  - src/auto_skills_fetcher/ingest.py
  - src/auto_skills_fetcher/crawler.py
---
# trends — 趨勢雷達（設計 §8，計畫 P4）

自動找出 GitHub 上當紅（hot）與上升中（rising）的 SKILL.md skills：六個候選來源
（S1 topic、S2 關鍵字、S3 程式碼搜尋、S4 awesome list 差異、S5 plugin marketplace、
S6 HN）都經過 API 預算控制；每次掃描記錄快照，歷史不足時以 fork 視窗估計 star 增量並
標為「估計」；依年齡同群計算 z-score；以異常偵測標記可疑灌星；只有確實含 SKILL.md 的
repo 才會評分並經由共用的 ingest 流程（安全掃描、五維評分）寫入 registry。

既有測試在本規格建立前就已通過，因此標為 legacy：不要求紅燈紀錄，改以突變測試證明測試
有效。每條 AC 以 `tests/x.py::Class::test_name` 對應單一測試案例。

## 預算與 HTTP（budget.py / sources.py）

- [AC-trends-1] `tests/test_trends_sources.py::BudgetTests::test_budget_exhaustion_returns_partial` 預算用完時來源 adapter 停止並回傳已取得的部分結果，不丟例外 (legacy)
- [AC-trends-2] `tests/test_trends_sources.py::BudgetTests::test_repo_signals_partial_when_core_budget_runs_out` repo 呼叫之後 core 預算耗盡，訊號標為 partial 而不是失敗 (legacy)
- [AC-trends-3] `tests/test_trends_sources.py::BudgetTests::test_refill_waits_at_most_60_seconds_total` search 每分鐘補充；整個 Budget 生命週期累計等待不超過 60 秒 (legacy)
- [AC-trends-4] `tests/test_trends_sources.py::BudgetTests::test_from_github_reads_rate_limit` 由 /rate_limit 讀取各類剩餘額度 (legacy)
- [AC-trends-5] `tests/test_trends_sources.py::BudgetTests::test_from_github_falls_back_when_unreachable` /rate_limit 無法連線時退回保守預設值 (legacy)
- [AC-trends-6] `tests/test_trends_sources.py::DefaultHttpGetTests::test_user_agent_token_scope_and_etag_cache` User-Agent 為 skillpack、token 只送往 api.github.com、ETag 快取 304 重用 (legacy)
- [AC-trends-7] `tests/test_trends_sources.py::DefaultHttpGetTests::test_default_http_get_truncated_body_is_a_network_failure` 成功回應的內容被截斷（IncompleteRead）或連線中斷視為網路失敗（status 0），不讓掃描中止 (legacy)
- [AC-trends-60] `tests/test_trends_sources.py::DefaultHttpGetTests::test_http_error_status_kept_when_error_body_is_truncated` HTTP 錯誤回應即使內容讀不到也保留原狀態碼（404 才能判定 not_found、30x 判定 moved），不改成 0 (legacy)
- [AC-trends-61] `tests/test_trends_sources.py::DefaultHttpGetTests::test_token_not_forwarded_on_cross_host_redirect` GitHub token 不會隨轉址送往其他主機 (legacy)

## 候選來源（sources.py S1–S6）

- [AC-trends-8] `tests/test_trends_sources.py::NormalizeRepoTests::test_variants_normalize_to_owner_name` 各種 GitHub URL / slug 正規化為小寫 owner/name (legacy)
- [AC-trends-9] `tests/test_trends_sources.py::NormalizeRepoTests::test_rejects_non_repo_links` topics、orgs、只有 owner、非 GitHub 連結都不算 repo (legacy)
- [AC-trends-10] `tests/test_trends_sources.py::ExtractReposTests::test_rejects_ellipsis_truncated_slugs` 以 `...` 或 `…` 截斷的連結文字不會被當成 repo 名稱 (legacy)
- [AC-trends-63] `tests/test_trends_sources.py::ExtractReposTests::test_only_github_hosts_match` 只接受 github.com / www.github.com 主機的連結，notgithub.com、gist.github.com、其他網址路徑中的 github.com 都不算 (legacy)
- [AC-trends-11] `tests/test_trends_sources.py::TopicSearchTests::test_topic_search_splits_when_over_1000` S1 依 created 視窗查詢，total_count 超過 1000 時對半切分 (legacy)
- [AC-trends-12] `tests/test_trends_sources.py::TopicSearchTests::test_topic_search_split_depth_capped_at_6` 切分深度最多 6 層，超過上限的分段標為 truncated (legacy)
- [AC-trends-13] `tests/test_trends_sources.py::TopicSearchTests::test_topic_search_weekly_windows_and_dedupe_across_topics` 依週切分，同一 repo 跨 topic 去重並累積 topics (legacy)
- [AC-trends-14] `tests/test_trends_sources.py::AwesomeDiffTests::test_awesome_diff_finds_newly_added_and_normalizes` S4 比對 README 目前與 N 天前版本，新增連結標為 newly_added (legacy)
- [AC-trends-15] `tests/test_trends_sources.py::AwesomeDiffTests::test_awesome_without_baseline_marks_nothing_new` 沒有舊版本 README 時不標任何「新收錄」 (legacy)
- [AC-trends-64] `tests/test_trends_sources.py::AwesomeDiffTests::test_awesome_keeps_current_links_when_budget_runs_out_before_baseline` 取得目前 README 後預算耗盡，仍保留已取得的連結（無基準、不標新收錄） (legacy)
- [AC-trends-65] `tests/test_trends_sources.py::AwesomeDiffTests::test_awesome_empty_old_readme_is_a_real_baseline` 舊版本 README 存在但為空檔時仍是有效基準 (legacy)
- [AC-trends-67] `tests/test_trends_sources.py::AwesomeDiffTests::test_awesome_unreadable_readme_payloads_are_skipped_not_fatal` README 回應不是檔案（非 JSON、沒有 content、目錄清單）時略過該清單或視為無基準，不會中止 (legacy)
- [AC-trends-16] `tests/test_trends_sources.py::HnTests::test_hn_extracts_github_repos_with_points` S6 從 HN 文章取出 GitHub repo 並保留最高分數；不對 HN 送 token (legacy)
- [AC-trends-17] `tests/test_trends_sources.py::HnTests::test_hn_takes_repo_from_href_not_truncated_link_label` HN story_text 先解 HTML 跳脫，只從 href 與文章 url 取 repo，不取被截斷的連結文字 (legacy)
- [AC-trends-18] `tests/test_trends_sources.py::CodeAndMarketplaceTests::test_code_search_groups_paths_by_repo` S3 `filename:SKILL.md` 依大小分段，同 repo 的路徑歸到同一候選 (legacy)
- [AC-trends-19] `tests/test_trends_sources.py::CodeAndMarketplaceTests::test_marketplace_search_parses_plugin_sources` S5 解析 marketplace.json，收入 marketplace repo 與 plugin 指向的 repo (legacy)

## 每個 repo 的原始訊號（sources.py）

- [AC-trends-20] `tests/test_trends_sources.py::RepoSignalTests::test_repo_404_skipped` 404 的 repo 被略過並記錄原因，不中止批次 (legacy)
- [AC-trends-21] `tests/test_trends_sources.py::RepoSignalTests::test_renamed_repo_followed_redirect_is_flagged` 改名後被轉址的 repo 標為 moved (legacy)
- [AC-trends-22] `tests/test_trends_sources.py::RepoSignalTests::test_fork_pagination_stops_at_30_days` fork 清單依時間分頁，越過 30 天即停止 (legacy)
- [AC-trends-23] `tests/test_trends_sources.py::RepoSignalTests::test_fork_pagination_capped_at_10_pages` fork 分頁最多 10 頁，未達 30 天邊界即標為 forks_truncated (legacy)
- [AC-trends-66] `tests/test_trends_sources.py::RepoSignalTests::test_fork_list_cut_by_budget_or_error_is_marked_truncated` fork 清單因預算耗盡或分頁失敗而不完整時標為 forks_truncated（計數為下限） (legacy)
- [AC-trends-24] `tests/test_trends_sources.py::RepoSignalTests::test_606_forks_counted_fully` 7 天內 606 個 fork 的熱門新 repo 能完整計數 (legacy)
- [AC-trends-25] `tests/test_trends_sources.py::RepoSignalTests::test_skill_paths_last_commit` 每個 SKILL.md 路徑的最後 commit 距今天數 (legacy)
- [AC-trends-26] `tests/test_trends_sources.py::RepoSignalTests::test_fetch_signals_for_reports_progress_every_n` 批次抓訊號時每 N 個 repo 與結束時經 log 回報進度；沒有 log 時不輸出 (legacy)

## 訊號、評分與防灌星（signals.py）

- [AC-trends-27] `tests/test_trends_signals.py::DeltaTests::test_delta_none_on_cold_start_and_interpolates` 快照不足、或視窗內沒有任何新觀測（過期資料）回傳 None（不是 0），否則線性內插 (legacy)
- [AC-trends-28] `tests/test_trends_signals.py::DeltaTests::test_fork_window_counts` 7 天 / 30 天 fork 數 (legacy)
- [AC-trends-29] `tests/test_trends_signals.py::DeltaTests::test_estimate_star_delta` 冷啟動估計 = fork 增量 × stars/forks 比例，forks 為 0 不會除以零 (legacy)
- [AC-trends-30] `tests/test_trends_signals.py::DeltaTests::test_estimate_star_delta_never_exceeds_total_stars` 估計的 star 增量不超過 repo 的總 stars (legacy)
- [AC-trends-31] `tests/test_trends_signals.py::ScoringTests::test_cohort_boundaries` 年齡分群 0–30 / 31–180 / 180 天以上 (legacy)
- [AC-trends-32] `tests/test_trends_signals.py::ScoringTests::test_hot_score_formula` hot 分數的加權公式 (legacy)
- [AC-trends-33] `tests/test_trends_signals.py::ScoringTests::test_rising_prefers_accelerating_young_repo_over_big_old_repo` rising 偏好加速中的年輕 repo，而不是老牌大 repo (legacy)
- [AC-trends-34] `tests/test_trends_signals.py::ScoringTests::test_small_cohort_falls_back_to_global` 同群樣本太少時改用全體統計 (legacy)
- [AC-trends-35] `tests/test_trends_signals.py::ScoringTests::test_single_sample_no_division_by_zero` 單一樣本、零變異不會除以零 (legacy)
- [AC-trends-36] `tests/test_trends_signals.py::ScoringTests::test_suspicious_star_burst_without_activity` star 暴增但沒有 fork 與 commit 標為可疑 (legacy)
- [AC-trends-37] `tests/test_trends_signals.py::ScoringTests::test_suspicious_ratio_above_cohort_p99` stars/forks 比例高於同群第 99 百分位標為可疑 (legacy)
- [AC-trends-38] `tests/test_trends_signals.py::ScoringTests::test_reason_marks_estimated` 白話理由註明「估計」與各項數字 (legacy)
- [AC-trends-39] `tests/test_trends_signals.py::ScoringTests::test_suspicious_label_lowers_scores` 可疑 repo 的分數被調降並加上 suspicious 標籤 (legacy)
- [AC-trends-40] `tests/test_trends_signals.py::ColdStartTests::test_acceleration_window_uses_age_not_30_days` 加速度的視窗依 repo 年齡截短 (legacy)
- [AC-trends-41] `tests/test_trends_signals.py::ColdStartTests::test_cold_start_reason_has_no_multiple` 冷啟動 repo 的理由不顯示「是 30 天平均的 N 倍」 (legacy)
- [AC-trends-42] `tests/test_trends_signals.py::ColdStartTests::test_cold_start_rising_ignores_acceleration` 冷啟動 repo 的 rising 改用依年齡正規化的速率 (legacy)
- [AC-trends-43] `tests/test_trends_signals.py::ColdStartTests::test_truncated_forks_shows_lower_bound` fork 清單被截斷時以「≥」顯示下限 (legacy)

## 儲存（store.py）

- [AC-trends-44] `tests/test_trends_signals.py::StoreTests::test_coexists_with_registry_tables` trend 資料表與 registry 共用同一個 sqlite (legacy)
- [AC-trends-45] `tests/test_trends_signals.py::StoreTests::test_snapshots_roundtrip_sorted` 快照依時間排序存取 (legacy)
- [AC-trends-46] `tests/test_trends_signals.py::StoreTests::test_scores_upsert_and_top` trend_scores upsert 與依標籤取前幾名；limit ≤ 0 回傳空清單 (legacy)
- [AC-trends-47] `tests/test_trends_signals.py::StoreTests::test_list_membership_keeps_earliest` awesome list 收錄紀錄保留最早時間 (legacy)

## 掃描、回測與排程（radar.py）

- [AC-trends-48] `tests/test_trends_radar.py::ScanTest::test_scan_records_snapshots_scores_and_ingests_top_n_with_skill_md` 掃描為所有候選記錄快照；依排名逐一確認 SKILL.md，只有含 SKILL.md 的前 N 名會被標籤、寫入 trend_scores、回傳並 ingest；404 repo 略過不中止 (legacy)

  註：hot / rising、同群統計與標籤門檻以「全部取得訊號的候選」為比較母體，在確認 SKILL.md 之前計算（設計 §8.4：先評分排名，前 N 名才進入既有流程）。確認 SKILL.md 每個 repo 都要花 API 呼叫，只在沿排名往下走時進行；候選本身都來自 skills 專屬來源，因此是合理的比較母體。沒有 SKILL.md 的 repo 不會被標籤、儲存或回傳。
- [AC-trends-49] `tests/test_trends_radar.py::ScanTest::test_scan_without_ingest_does_not_write_skills` ingest=False 時不寫入任何 skill (legacy)
- [AC-trends-50] `tests/test_trends_radar.py::ScanTest::test_second_scan_uses_snapshot_deltas` 有足夠快照時改用實際差值，不再標為估計 (legacy)
- [AC-trends-51] `tests/test_trends_radar.py::ScanTest::test_scan_logs_progress_per_phase_and_every_n_repos` 掃描依階段與每 N 個 repo 經 log 輸出進度，不會等到結束才有輸出 (legacy)
- [AC-trends-59] `tests/test_trends_radar.py::ScanTest::test_scan_progress_every_below_one_logs_every_repo` progress_every 小於 1 時視為每個 repo 都回報 (legacy)
- [AC-trends-52] `tests/test_trends_radar.py::DomainTest::test_classify_domain` 依 domain_queries 關鍵字分類領域 (legacy)
- [AC-trends-53] `tests/test_trends_radar.py::BacktestTest::test_insufficient_history` 快照不足 14 天時回報還需幾天 (legacy)
- [AC-trends-54] `tests/test_trends_radar.py::BacktestTest::test_empty_db_is_insufficient` 沒有快照時回報 insufficient (legacy)
- [AC-trends-55] `tests/test_trends_radar.py::BacktestTest::test_precision_with_enough_history` 歷史足夠時計算 rising 前 20 名的命中率 (legacy)
- [AC-trends-56] `tests/test_trends_radar.py::PlistTest::test_plist_content` launchd plist 每日 09:00 執行 trends scan，路徑正確跳脫 (legacy)

## 共用 ingest（ingest.py）

- [AC-trends-57] `tests/test_trends_ingest.py::IngestRepoSkillsTests::test_safe_blocked_and_failed_skills_are_counted_and_stored_correctly` 安全的 skill 寫入 registry；未通過安全掃描的被隔離；抓取失敗、空內容、解析失敗都計為 skipped (legacy)
- [AC-trends-62] `tests/test_trends_ingest.py::IngestRepoSkillsTests::test_network_failures_beyond_urllib_errors_skip_the_skill_not_the_repo` 逾時、連線重設、內容截斷只讓該 skill 計為 skipped，同 repo 的其他 skill 繼續處理 (legacy)
- [AC-trends-58] `tests/test_trends_ingest.py::IngestRepoSkillsTests::test_repo_without_skill_md_ingests_nothing_and_paths_are_capped` 沒有 SKILL.md 的 repo 不寫入任何 skill（仍記錄一筆 repo star 快照，供 discover 的 90 天成長估計，與原 `_cmd_discover` 行為相同）；每個 repo 最多 max_skills 個 skill (legacy)
