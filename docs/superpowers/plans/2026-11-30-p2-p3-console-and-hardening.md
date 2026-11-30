# P2 控制台前端 + P3 收尾強化：實作計畫

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal：**
- **P2：** 用一個本機控制台完成這些事：瀏覽 skills、組 bundle、安裝到各 agent、檢查 MCP 內容、看驗證收據、處理更新。
- **P3：** 補上 P0 延後的部分：
  - 用整個 skill 目錄樹的雜湊固定版本
  - `SKILLPACK_HOME`
  - 安裝前顯示 diff 並備份
  - Gemini CLI adapter
  - Claude 原生安裝
  - 把舊儀表板移出主程式

**Architecture：**
- 後端是 `src/auto_skills_fetcher/ui_server.py`（Starlette + uvicorn，`mcp` 已經帶入這兩個套件），提供 JSON API，也提供建置後的前端靜態檔。
- 前端是 `web/`（Vite + React + TypeScript），建置輸出到 `src/auto_skills_fetcher/web_dist/`，跟著 Python 套件一起發佈。

**Tech Stack：** Starlette 1.x、uvicorn、Vite、React 18、TypeScript，以及 Node 24（本機已有）。

**Spec：** `docs/superpowers/specs/2026-11-30-skills-over-mcp-console-design.md` §5.6、§5.7、§6.1

## Global Constraints

- 只綁 `127.0.0.1`。啟動時產生一次性 token，每個 `/api/*` 請求都要帶 `X-Skillpack-Token` header，否則回 401。token 只透過啟動時印出的網址參數 `?t=` 傳給前端。
- 會寫入的 API（安裝、移除、改 bundle、採用更新）必須先呼叫 `/plan` 端點拿到 diff，再帶 `plan_id` 呼叫 `/apply`。
- 收據頁只讀資料：**不提供**任何改收據、核准測試修改的 API（§6.1-1）。
- 介面文字一律用臺灣繁體中文，並支援深色與淺色模式。

## Review Focus

1. registry 是空的（從沒 sync 過）→ Catalog 顯示「先執行同步」的空白狀態和按鈕，不顯示錯誤。
2. 某個 agent 的 CLI 沒有安裝 → Agents 頁顯示「未偵測到」，安裝按鈕停用，其他 agent 照常操作。
3. 登錄過的專案資料夾已被刪除 → Receipts 頁把該專案標為「找不到」，其他專案照常顯示。
4. bundle 中某個 skill 的固定雜湊與目前版本不同 → Bundles 和 Updates 頁標成「待採用」，MCP 照常提供原本固定的版本，不會讓 skill 消失。
5. 兩個瀏覽器分頁同時修改 bundle → 後寫入的一方收到 409，提示重新載入，不能默默覆蓋。

---

### Task P3-1：版本固定、資料位置、安裝 diff 與備份、更多 agent

**Files：**
- 修改 `registry.py`、`mcp_server.py`、`agent_mcp.py`、`cli.py`、`pack_manager.py`
- 新增 `src/auto_skills_fetcher/paths.py`、`src/auto_skills_fetcher/pinning.py`
- 測試：`tests/test_pinning.py`、`tests/test_agent_mcp.py`（擴充）

**Interfaces（Produces）：**
- `paths.skillpack_home() -> Path`：優先使用 `$SKILLPACK_HOME`；否則，如果 repo 內的 `.skillpack/registry.sqlite` 存在就沿用（相容舊資料）；都沒有則用 `~/.skillpack`。
- `paths.default_db()`、`paths.default_bundles_cfg()`：bundles 優先用 `skillpack_home()/bundles.yaml`，不存在時回退到 repo 的 `config/bundles.yaml`。
- `pinning.skill_tree_hash(raw_content: str, files_dir: Path) -> str`：SKILL.md 加上 bundle 快取中所有檔案，依路徑排序後算雜湊。
- `registry`：`skills` 表新增 `tree_hash TEXT DEFAULT ''`，用 `ALTER TABLE` 做遷移，舊資料庫也能用。新增 `pending_updates` 表，欄位為 `(skill_name, skill_id, tree_hash, raw_content, fetched_at)`。
- `bundles.yaml` 的每個 bundle 可以寫 `pins: {skill_name: tree_hash}`；`skillpack bundle pin <bundle>` 會把目前的雜湊寫進 `pins`。
- `mcp_server.resolve_bundle_skills`：
  - skill 有 pin，且 registry 中有 tree_hash 相符的那一筆 → 提供那一筆。
  - 有 pin，但 registry 只剩新版 → 照樣提供新版，但 stderr 寫警告，`list_skills` 中加上 `"pending_update": true`。
  - 沒有 pin → 依現有規則挑選。
- `skillpack bundle approve <bundle> <skill>`：把 pin 更新成 registry 目前的 tree_hash。
- `skillpack bundle list|pin|approve|create <name> --skills a,b,c|delete <name>`
- `agent_mcp`：
  - 新增 `gemini` adapter，指令是 `gemini mcp add -s user <name> <cmd...>`，實作前先用 `--help` 確認；CLI 不存在就回報 `skipped`。
  - 新增 `plan_install(...) -> {"agent": {"before": str, "after": str, "diff": str}}`：讀取設定檔（`~/.claude.json` 的 `mcpServers` 片段、`~/.codex/config.toml`、agy 的設定）做文字 diff，讀不到就寫「由 agent CLI 管理」。
  - `install()` 執行前先把上述設定檔備份到 `skillpack_home()/backups/<ts>/`。
  - 新增 `rollback(ts)`。
- `skillpack mcp install --native`：只對 claude 有效，額外把 bundle 中的 skills 複製到 `~/.claude/skills/`，使用既有的 assemble 邏輯。
- `skillpack mcp rollback --backup <ts>`

- [ ] 先寫會失敗的測試：
  - `test_tree_hash_changes_when_reference_changes`
  - `test_pinned_skill_served_until_approved`
  - `test_skillpack_home_env_override`
  - `test_gemini_add_command`
  - `test_install_backs_up_configs`（用 `tmp HOME`）
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期全部 PASS。

### Task P3-2：舊儀表板移出主程式

- [ ] `git mv` 以下檔案到 `extras/domain-dashboards/`，保留原本的目錄結構，並附一份 README 說明如何執行：
  - `src/auto_skills_fetcher/assistant_hubs.py`
  - `academic_ops.py`
  - `github_pm.py`
  - `skills/project-command-center/scripts/serve_dashboard.py`
  - `assets/dashboard.html`
- [ ] `cli.py` 中的 `dashboard`、`launch`、`github-sync` 三個指令改成印出一行提示「已移到 extras/domain-dashboards」，並以結束碼 2 離開。
- [ ] `project-command-center` 這個 skill 本身（`SKILL.md`、`audit_project_hub.py`、`references`）留在原處。
- [ ] `test_pipeline.py` 中依賴這些模組的測試移到 `extras/domain-dashboards/tests/`。主套件的測試必須全數通過。

### Task P2-1：後端 API（`ui_server.py`）

**Interfaces（Produces）：** 所有 JSON 端點都以 `/api` 開頭。

- `GET /api/catalog?q=&domain=&min_score=&security=` → `[{skill_id, name, description, domain, repo, url, score_total, scores{...}, security_passed, tree_hash, estimated_tokens}]`
- `GET /api/skills/{skill_id}` → `{..., raw_content, files: [relpath], security_findings}`
- `POST /api/sync`、`POST /api/discover`：在背景執行既有的 `sync`／`discover`，回傳 `{job_id}`。`GET /api/jobs/{id}` 回傳 `{status, log_tail}`。
- `GET /api/bundles` → `[{name, description, from_pack, skills: [{name, pinned, tree_hash, pending_update}], token_estimate, collisions}]`。觸發衝突用 `pack_manager.detect_trigger_collisions`。
- `POST /api/bundles/plan`，body 為 `{name, skills, description, etag}` → 回傳 `{plan_id, diff}`。`POST /api/bundles/apply`，body 為 `{plan_id}`；etag 不符時回 409。
- `GET /api/agents` → `[{agent, detected: bool, cli_path, installed_bundles: [name]}]`。用 `<cli> mcp list` 解析出前綴為 `skillpack-` 的項目。
- `POST /api/agents/plan`，body 為 `{bundle, agents, scope, action: install|uninstall, native}` → 回傳 `{plan_id, diffs}`。`POST /api/agents/apply`，body 為 `{plan_id}`。
- `GET /api/inspector/{bundle}` → 實際以 stdio 啟動 bundle 的 MCP server，回傳 `{tools, resources}`。`POST /api/inspector/{bundle}/call`，body 為 `{tool, args}`，回傳 `{result}`。用 `mcp` 2.x 的 client（`mcp.client.stdio`）。
- `GET /api/receipts` → `[{project, path, exists, features: [FeatureStatus 的 JSON]}]`。專案清單來自 `skillpack_home()/projects.json`，各專案的狀態用 `auto_skills_fetcher.verify.engine.status(root)` 取得，以 lazy import 呼叫；P1 還沒完成時回傳 `[]`。
- `GET /api/receipts/{project}/{feature}` → `{entries, status}`；`GET /api/logs?project=&path=` 只能讀取該專案 `.verify/logs/` 底下的檔案。
- `POST /api/receipts/{project}/{feature}/recheck`，body 為 `{sample}` → 呼叫 `engine.check`。
- `GET /api/updates` → `pending_updates` 表加上 `check-updates` 的結果，每一筆附上 diff。`POST /api/updates/plan` 與 `/apply`，用來採用更新，內部呼叫 `bundle approve`。
- `skillpack ui [--port 8765] [--no-open]`：啟動伺服器、印出含 token 的網址，並自動開啟瀏覽器。

測試：`tests/test_ui_server.py`，使用 Starlette 的 `TestClient`（需要 httpx，`mcp` 已帶入）。測試項目：
- `test_requires_token`
- `test_catalog_empty_registry_ok`
- `test_bundle_plan_apply_and_409`
- `test_receipts_missing_project_flagged`
- `test_logs_path_traversal_blocked`

- [ ] 先寫會失敗的測試。
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task P2-2：前端（`web/`）

**Files：**
- `web/package.json`、`web/vite.config.ts`（`build.outDir = ../src/auto_skills_fetcher/web_dist`；開發時把 `/api` proxy 到 `127.0.0.1:8765`）
- `web/src/{main.tsx, api.ts, App.tsx, pages/*.tsx, styles.css}`

**畫面：** 左側固定導覽列，右側是內容區。

- 頂部：每個專案的收據總覽，每個專案一列，例如「✅ 3 個 feature 全綠／❌ 1 個缺口」，點一下就跳到 Receipts 頁。
- 各頁：
  - **Catalog**：搜尋框加篩選器，結果以表格呈現，點一列打開右側抽屜，顯示 SKILL.md 原文和安全掃描結果。
  - **Bundles**：左側是 bundle 清單，右側是組裝區。從 Catalog 的搜尋結果勾選加入 skill，即時顯示衝突、token 數和版本固定狀態。儲存前先跳出 diff 確認視窗。
  - **Agents**：用矩陣呈現 agent × bundle 的安裝狀態，按安裝或移除會先跳出 diff 確認，也提供 rollback 選單。
  - **Inspector**：選一個 bundle，列出它的 tools 和 resources，可以填參數試呼叫。
  - **Receipts**：依專案、feature、AC 分層。每條 AC 一列，顯示狀態燈號、對應測試和主張，以及「看 log」連結。另外顯示突變分數、Codex 審查結果（可展開看 blocking 項目），並提供「重新驗證（抽查／全部）」按鈕。
  - **Updates**：每一筆待更新項目附上 diff，可以採用或略過。
- `api.ts`：從 `location.search` 讀出 `t` 存進記憶體，每個請求都帶上 header，並把所有端點包成有型別的函式。
- 不使用 UI 元件庫，只寫 CSS 變數，用 `prefers-color-scheme` 支援深色模式。

- [ ] `npm create vite`（或手動建立）後執行 `npm i`。
- [ ] 逐頁實作。
- [ ] 執行 `npm run build`，確認輸出到 `web_dist/`。
- [ ] 執行 `skillpack ui --no-open`，用 Agent Eye 瀏覽器開啟，逐頁截圖確認沒有 console error。

### Task P2-3：整合與 README

- [ ] 在 `pyproject.toml` 加上 `[tool.setuptools.package-data]`，把 `web_dist/**` 打包進套件。
- [ ] 改寫 README：控制台、Skills over MCP、TDD+SDD 驗證、各 agent 安裝方式，並放上架構圖（archify 匯出的 SVG）。舊儀表板的段落移到 extras 的 README。
