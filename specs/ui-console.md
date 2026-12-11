---
feature: ui-console
paths:
  - src/auto_skills_fetcher/ui_server.py
---
# ui-console — 本機控制台後端（設計 §5.6 / §6.1，計畫 Task P2-1）

`skillpack ui` 啟動的 Starlette JSON API（`ui_server.py`）。只綁 127.0.0.1、啟動時產生
一次性 token；所有寫入都走 plan → diff → apply；收據只讀，不提供任何核准或修改收據的 API
（§6.1 第 1 點：核准測試修改只能在 PR 上由使用者加 label 完成）。

範圍說明：

- 前端（`web/`，React + Vite）與建置產物（`web_dist/`）被 `.verify/config.yaml` 的
  `ignore` 排除，不在本規格的突變測試範圍內。前端行為（例如 Trends 頁可疑 repo 的警告與
  確認勾選框）已在實際瀏覽器中人工檢查；後端對應的強制檢查由下方 AC 覆蓋。
- 已在本規格建立前通過的測試標為 legacy：不要求紅燈紀錄，改以突變測試證明測試有效。
  標為 legacy 但本次才補上的測試，測的是規格建立前就已存在的行為（因此無法走紅燈）。
- 每條 legacy AC 以 `tests/test_ui_server.py::UiServerTests::test_name` 對應單一測試案例。

## 認證與綁定

- [AC-ui-console-1] `tests/test_ui_server.py::UiServerTests::test_requires_token` 每個 `/api/*` 請求都必須帶正確的 `X-Skillpack-Token`，缺少、錯誤或只放在 query string 都回 401；靜態前端頁面不需要 token (legacy)
- [AC-ui-console-2] `tests/test_ui_server.py::UiServerTests::test_serve_binds_localhost_and_warns_otherwise` `serve()` 預設綁 127.0.0.1 不發警告，印出含 token 的網址；綁定到非本機位址時在 stderr 警告區網可連線，0.0.0.0 時顯示網址改用 127.0.0.1 (legacy)
- [AC-ui-console-16] `tests/test_ui_server.py::UiServerTests::test_ac_ui_console_16_ipv6_bind_prints_bracketed_url` 綁定 IPv6 位址時，印出與自動開啟的網址以方括號包住位址（例如 `http://[::1]:8765/?t=…`），可被正確解析；`::`（所有介面）與 0.0.0.0 一樣顯示 127.0.0.1 並發出警告（Codex 審查第 2 輪）

## Bundle 編輯：plan → apply

- [AC-ui-console-3] `tests/test_ui_server.py::UiServerTests::test_bundle_plan_apply_and_409` plan 只回傳 diff 與 plan_id、不寫檔；apply 才寫入；plan_id 只能用一次（再用回 404）；bundles.yaml 在 plan 之後被改過（ETag 不符）時 apply 與 plan 都回 409；觸發衝突與 token 預估正確 (legacy)
- [AC-ui-console-4] `tests/test_ui_server.py::UiServerTests::test_plan_ids_expire_and_are_kind_scoped` plan_id 超過 15 分鐘失效（回 404 且被清除），其他種類（agents）的 plan_id 不能拿來套用 bundle (legacy)
- [AC-ui-console-5] `tests/test_ui_server.py::UiServerTests::test_builtin_bundle_is_flagged_and_not_editable` 內建 bundle（`builtin:`）在清單中標示 builtin，plan 編輯時回 400 (legacy)
- [AC-ui-console-6] `tests/test_ui_server.py::UiServerTests::test_inspector_refuses_tool_calls_on_builtin_bundle` Inspector 拒絕試呼叫內建 bundle 的工具（回 400，且不啟動 MCP session） (legacy)
- [AC-ui-console-13] `tests/test_ui_server.py::UiServerTests::test_ac_ui_console_13_expired_plan_is_purged_on_access` 以過期的 plan_id 套用時回 404，且該 plan 當場被清除（不依賴之後建立新 plan 才清理）；種類不符的 plan 不會被消耗（Codex 審查第 1 輪）
- [AC-ui-console-15] `tests/test_ui_server.py::UiServerTests::test_ac_ui_console_15_radar_only_database_does_not_break_bundle_plan` 資料庫只有趨勢雷達的資料表（尚未同步、沒有 `skills` 表）時，bundle plan 仍正常回 200、不回 500（Codex 審查第 1 輪）
- [AC-ui-console-12] `tests/test_ui_server.py::UiServerTests::test_ac_ui_console_12_suspicious_repo_requires_explicit_ack` 加入的新 skill 若來自趨勢雷達標為 `suspicious` 的 repo，bundle plan 在沒有 `acknowledge_suspicious: true` 時回 400，訊息含「⚠️ 此 repo 被標為可疑：<理由>」；明確確認後 plan 成功並在回應中列出可疑項目；已在 bundle 中的 skill 與非可疑 repo 不受影響

## Catalog

- [AC-ui-console-7] `tests/test_ui_server.py::UiServerTests::test_catalog_empty_registry_ok` registry 不存在時回空陣列且 GET 不會建立 registry；篩選（q / min_score / security）與 skill 詳情、找不到時 404 (legacy)

## 收據與 log（只讀）

- [AC-ui-console-8] `tests/test_ui_server.py::UiServerTests::test_receipts_missing_project_flagged` 已登錄但資料夾不存在的專案標為 `exists: false`、不列 feature；存在的專案列出各 feature 狀態；查不存在的專案、或存在專案中不存在的 feature 回 404，不合法 feature 名稱回 400 (legacy)
- [AC-ui-console-9] `tests/test_ui_server.py::UiServerTests::test_logs_path_traversal_blocked` `/api/logs` 只讀 `<專案>/.verify/logs/` 底下的檔案；`..`、絕對路徑、指向外部的 symlink 都被擋 (legacy)
- [AC-ui-console-10] `tests/test_ui_server.py::UiServerTests::test_receipts_are_read_only` 收據沒有任何寫入端點：對收據路徑的 POST/PUT/PATCH/DELETE 不被接受、收據檔不變；唯一的 POST 是 recheck，它實際呼叫驗證引擎 `engine.check(root, feature, n)`（抽查 n=3、指定數量或全部），引擎不可用時回 503 (legacy)

- [AC-ui-console-14] `tests/test_ui_server.py::UiServerTests::test_ac_ui_console_14_logs_dir_symlinked_outside_project_is_refused` `.verify/logs` 或 `.verify` 本身是指向專案外的 symlink 時，`/api/logs` 拒絕讀取；專案路徑本身經由 symlink 登錄時，專案內的 log 仍可讀（Codex 審查第 1 輪）

## 趨勢雷達

- [AC-ui-console-11] `tests/test_ui_server.py::UiServerTests::test_trends_top_and_scan` `/api/trends` 依分數排序、label 篩選、不合法 label 回 400；掃描以背景工作執行（HTTP 回應先返回、工作仍在 running），雷達模組不可用時回 503 (legacy)
