# Skills over MCP 控制台 + TDD/SDD 驗證收據：設計文件

日期：2026-11-30　狀態：待核准　分支：`feat/initial-auto-skills-fetcher`

標記說明：**【使用者】** 是使用者在對話中明確說過的；**【決定】** 是設計者代為決定的（使用者授權「自己腦補」），可推翻。

---

## 1. 目的與原因

**【使用者】** 把 Auto-Skills-Fetcher 從「PM／學術／秘書三套應用儀表板」改成：

1. 一個前端控制台，管理所有從 GitHub 抓來的好用 skills；
2. 在控制台把 skills 組裝成 MCP server（Skills over MCP）；
3. 一鍵安裝到本機各種 agents（Claude Code、Codex、Antigravity…）。

**【使用者】** 另外要一套驗證機制，在開發**任意專案**時都能用很簡單的方式證明「準確」與「功能完整」：

- 想看到實際的 log，但懶得自己看 → 預設只看結論，需要時可點開原始 log。
- 「完整」的標準由測試決定，開發流程採 **TDD + SDD**。
- 規格沒有固定放在哪裡（issue、對話、文件都有可能）。

「零知識證明」是使用者的比喻，意思是「不必逐行看也能相信」。本設計用**防竄改的檢查收據**實現，不做密碼學上的 ZKP（ZKP 解決的是隱藏秘密，這裡不需要隱藏任何東西）。

## 2. 目標／非目標／反目標

**目標**

- G1 任何 MCP 相容 agent 都能透過 MCP 拿到被選進 bundle 的 skills，且只先載入名稱與描述（分段載入）。
- G2 控制台可：瀏覽 registry、組 bundle、檢視 MCP 對外內容、安裝／移除到 agent、檢視驗證收據。
- G3 在任一專案中：規格的每條驗收條件（AC）→ 對應測試 → 紅燈紀錄 → 綠燈紀錄 → 收據。缺任何一環就是「缺口」。
- G4 **【使用者】** 收據全綠之前，實際擋下、不只是提醒：agent 收尾（hook）、git commit（pre-commit）、CI/CD（必要檢查）三層都要擋，並搭配嚴格的自我檢查。
- G6 **【使用者】** Codex 擔任第三方測試與審查 agent，進行嚴格審查；審查未通過不算綠。
- G7 **【使用者】** 開發 agent 提出的每一項證據，都必須能被系統用上述方法驗證；使用者「不用知道方法，但可以確定它是對的」。使用者唯一需要信任的是驗證器本身（本系統程式碼 + CI），不需要信任開發 agent 或 Codex 的說法。
- G5 使用者只看收據一行結論即可；每個結論都能點到原始 log。

**非目標**

- 不做密碼學 ZKP、不上鏈、不做遠端公證。
- 不做雲端多使用者服務；全部在本機。
- 第一版不支援 Cursor／Windsurf 等其他 agent 的安裝（adapter 介面要允許日後加）。
- 不重寫爬蟲、評分、安全掃描。

**反目標（技術上能動但算失敗）**

- 收據由 agent 自己宣稱的內容產生（例如 agent 回報「測試通過」就記綠燈）。測試必須由系統自己執行。
- 測試在紅燈後被改弱（刪 assert、加 skip）仍然得到綠燈收據。
- 安全掃描沒過或未固定版本的 skill 能進到 MCP bundle。
- 改 agent 設定檔時沒有備份、或覆蓋使用者原有的 MCP 設定。
- 控制台又長成某個領域的應用（甘特圖、論文表…）。

## 3. 限制

- Python ≥ 3.10，沿用現有套件結構 `src/auto_skills_fetcher/`。
- 現有模組可沿用：`crawler.py`、`parser.py`、`security.py`、`scorer.py`、`matcher.py`、`registry.py`（SQLite）、`pack_manager.py`（pack 解析、觸發衝突、diff、rollback）、`config/packs.yaml`。
- 工作樹有約 2100 行未 commit 修改（儀表板相關）。動工前先 commit 在目前分支保存，不丟棄。
- 不同 agent 的 hook 能力不同：Claude Code 的 Stop hook 可阻擋結束；Codex、Antigravity 的阻擋能力需實作時在本機確認，不能確認就只靠 git pre-commit。
- MCP 尚無「skills」的正式標準，對外形式要集中在一層轉接，日後好改。

## 4. 考慮過的做法

### 4.1 Skills 如何交給 agent

| 做法 | 取捨 |
|---|---|
| A. 只複製 SKILL.md 檔案（現況） | 原生觸發最好；但每個 agent 路徑不同、更新要逐一同步、不支援的 agent 用不了 |
| B. 只走 MCP | 一處管理、所有 MCP agent 通用；但 Claude Code 原生 skill 自動觸發的效果較好 |
| **C. MCP 為主，Claude Code 可選擇同時原生安裝【決定】** | 兼顧通用與原生觸發；代價是多一條安裝路徑要維護 |

### 4.2 MCP server 的執行方式

| 做法 | 取捨 |
|---|---|
| **A. stdio，每個 agent 各自啟動 `skillpack mcp serve --bundle X`，設定寫在使用者層級（全域）【決定】** | 不需常駐程式、最穩；改 bundle 後 agent 下次啟動 server 才生效 |
| B. 常駐 HTTP gateway `/mcp/<bundle>` | 熱更新；但要管背景程序、port、開機啟動 |

先做 A；server 每次 `list_skills` 時重讀 bundle 檔，所以多數情況下改 bundle 不必重啟。B 列為日後選項。

### 4.3 驗證收據誰來產生

| 做法 | 取捨 |
|---|---|
| A. 只提供 MCP 工具，agent 自己呼叫 | agent 可以不呼叫或少呼叫 → 違反反目標 |
| B. 只靠 git hook／CI | 抓不到「紅燈」那一刻，無法證明測試有效 |
| **C. MCP 工具 + 系統自己執行測試 + hook 強制【決定】** | 紅綠燈都由系統實跑；hook 保證不會跳過 |

### 4.4 強制程度

**【使用者】** 三層實際阻擋：agent 收尾 hook + git pre-commit + CI/CD 必要檢查，加上嚴格自我檢查與 Codex 第三方審查。理由：只靠提醒的話，懶得看就等於沒擋；只擋本機可以被 `--no-verify` 或換 agent 繞過，CI 是最後一道無法繞過的關。

## 5. 設計

### 5.1 元件總覽

```
GitHub → crawler → parser+security（安全關卡）→ scorer/matcher → Registry(SQLite)
                                                             ↑
使用者 → 控制台(前端) → skillpack ui API ─→ bundles.yaml ←─ skillpack mcp serve ← agents(stdio)
                              └→ Agent adapters → 寫入各 agent 的 MCP 設定與 hook
專案內：verify 引擎（跑測試、存 log、產收據）← MCP 驗證工具／hook／pre-commit
```

架構圖：`.archify/architecture-skills-over-mcp-20261130-211722/skills-over-mcp.html`（不含驗證部分）。

### 5.2 Bundle 定義

- **【決定】** 新檔 `config/bundles.yaml`。現有 `packs.yaml` 的 pack 可直接當 bundle 來源（`from_pack: academic-research`），也可手動列 skills。
- 每個 skill 固定 `content_hash`（registry 已有）。hash 變了要經控制台 Updates 頁確認才更新。
- bundle 欄位：`name`、`description`、`skills[]`（`id` + `content_hash`）、`expose`（`tools`/`resources`/`prompts` 開關）、`allow_script_tools`（預設 false）。

### 5.3 Skills over MCP 對外介面

新模組 `src/auto_skills_fetcher/mcp_server.py`，使用官方 Python `mcp` SDK（FastMCP）。

- Tools：`list_skills()` → 名稱＋描述；`load_skill(name)` → SKILL.md 全文；`read_skill_file(name, path)` → references／scripts 文字（只限 bundle 快取內路徑，防路徑穿越）。
- Resources：`skill://<name>/SKILL.md`、`skill://<name>/<relpath>`。
- Prompts（可關）：每個 skill 一個 prompt，供 slash command 使用。
- 只輸出 registry 中安全掃描通過、hash 相符的內容；不相符就不提供並記錄警告。
- 轉接層 `skill_exposure.py`：決定 skill 如何映射成 tools／resources／prompts，日後標準出來只改這裡。

### 5.4 Agent adapters

新模組 `src/auto_skills_fetcher/agents/`，每個 agent 一個 adapter，介面：`detect()`、`read_config()`、`plan_install(bundle) -> diff`、`apply(diff)`（先備份）、`uninstall()`、`rollback()`、`install_hooks()`。

| Agent | MCP 設定位置（實作時在本機確認） | 收尾攔截 |
|---|---|---|
| Claude Code | `claude mcp add --scope user` 或 `~/.claude.json`；專案層 `.mcp.json` | Stop hook（可阻擋） |
| Codex | `~/.codex/config.toml` 的 `[mcp_servers.<name>]` | 能阻擋就用；否則僅 pre-commit |
| Antigravity | 其 MCP 設定檔（路徑待確認） | 同上 |
| Gemini CLI | `~/.gemini/settings.json` 的 `mcpServers` | 同上 |

只改自己加的那幾筆，用名稱前綴 `skillpack-` 辨識，不動使用者原有設定。

### 5.5 驗證引擎（TDD + SDD 收據）

新模組 `src/auto_skills_fetcher/verify/`，同時以 MCP bundle `verify` 提供給 agent。

**證據契約：agent 只能提出主張，證據由系統產生【使用者 G7】**

核心原則：開發 agent 寫的任何「我做了 X、X 是對的」都不算證據。證據必須是**系統可以重新執行並得到相同結果的東西**。這就是「零知識」的實際意思：使用者不用懂方法，只要信任驗證器，就能確定結果正確。

- agent 提交的是**主張（claim）**，格式固定：`{ac_id, kind, how_to_reproduce, expected}`。系統拒收自由文字形式的證據。
- 允許的主張種類（白名單，第一版）：
  - `test`：測試 ID → 系統跑測試，讀 JUnit 結果。
  - `command`：指令與預期的結束碼或輸出比對規則 → 系統在沙箱中執行。
  - `http`：請求與預期回應比對規則 → 系統啟動服務後實際發送請求。
  - `ui`：頁面網址、操作步驟、DOM 斷言 → 系統用無頭瀏覽器執行；截圖只當附件，判定看斷言結果。
  - `artifact`：產出檔案路徑與檢查規則（schema、雜湊、內容斷言）→ 系統自己檢查。
- **重現在乾淨環境**：系統在 `git worktree` 中 checkout 收據記錄的 commit，用 `.verify/config.yaml` 的安裝指令重建環境再執行，不使用 agent 工作目錄中的任何狀態。CI 再用同樣方式重做一次，作為第二個獨立驗證者。
- **證明測試有效：突變測試**。紅燈只能證明測試在「當時」會失敗。綠燈後，系統會自動在 AC 對應的實作程式碼中注入小改動，例如把 `>` 改成 `>=`、把回傳值改掉、刪掉一行。注入後的版本，對應的測試必須失敗。沒有被測試抓到的改動，代表測試有漏洞，列為缺口。
  - 每條 AC 的突變分數記在收據上，未達門檻（預設 80%，可設定）不算綠。
  - 只對本次 diff 涉及的程式碼執行，控制成本。
  - Python 用 `mutmut`，JS/TS 用 `Stryker`。不支援的語言標 `mutation-unsupported`，在收據上清楚顯示，不假裝通過。
- **抽查重驗**：使用者任何時候執行 `skillpack verify check`，或在控制台按「重新驗證」，系統會從收據中隨機抽出主張，在乾淨環境重跑；也可以選擇全部重跑。結果與收據不符，就標 `tampered` 並讓 feature 變紅。
- **信任鏈**：收據上每個 pass 都對應「系統親自執行的紀錄」，包含指令、環境雜湊、log 雜湊。開發 agent 和 Codex 都無法直接寫入 pass，只能提出主張或審查意見。收據寫入只由驗證器執行；MCP 工具不提供直接寫收據的介面。

使用者看到的只有一行，例如：

```
foo / login   ✅ 已驗證   8 項主張全部由系統在乾淨環境重現 · 突變分數 91% · Codex 審查通過 · CI 通過
```

點開才看到各項主張、重現指令與原始 log。

**規格（SDD）**

- **【使用者】** 規格沒有固定位置。**【決定】** 系統在每個專案統一整理到 `specs/<feature>.md`；來源可以是 issue、對話、既有文件，由 agent 透過 `spec_import` 工具寫入。
- 每條驗收條件格式：`- [AC-<feature>-<n>] <可測試的敘述>`。
- 一份規格對應一個 feature，收據以 feature 為單位。

**測試對應**

- 測試以名稱或標記帶上 AC 編號（pytest：`@pytest.mark.ac("AC-login-1")` 或測試名含 `ac_login_1`；JS：測試標題含 `[AC-login-1]`；其他語言以測試名稱比對）。
- 統一用 JUnit XML 讀結果（pytest、jest、vitest、go test via gotestsum、cargo nextest 都可輸出），所以不必為每種語言寫解析器。
- 測試指令自動偵測（`pyproject.toml`→pytest、`package.json` scripts→jest/vitest、`go.mod`、`Cargo.toml`），可在 `.verify/config.yaml` 覆寫。

**紅→綠證據**

1. `verify_red(ac_ids)`：系統執行對應測試，必須「失敗」，記錄：測試檔內容雜湊、實作檔（非測試檔）樹雜湊、commit、log、時間。
2. `verify_green(ac_ids)`：系統再執行，必須「通過」，並檢查**測試檔雜湊與紅燈時相同**；不同就標「測試在紅燈後被修改」，需要重新走紅燈（或由使用者在控制台核准這次修改）。
3. 弱化偵測：green 時掃描測試檔新增的 `skip`／`xfail`／`only`／被刪除的 assert，有就標缺口。

**收據**

- 存放：`.verify/receipts/<feature>.json`（**【決定】** 進版控，小、可審查）；原始 log 存 `.verify/logs/`（不進版控，收據內記錄 log 的 SHA-256，可驗證 log 未被改）。
- 每筆紀錄串成雜湊鏈（每筆含前一筆的 hash），事後改任一筆都會被發現。
- 收據狀態：每條 AC 為 `pass`／`fail`／`no-test`／`no-red`／`tampered`／`review-blocked`；feature 只有全部 `pass`、自我檢查全過、Codex 審查通過才算綠。

**嚴格自我檢查（系統執行的確定性檢查，不是 agent 口頭保證）**

收尾前由 `verify_selfcheck` 一次跑完，任一項失敗就不算綠：

1. 規格每條 AC 都有對應測試（無 `no-test`）。
2. 每個 AC 測試都有紅燈紀錄，且紅燈後測試檔未被修改。
3. 新增的 skip／xfail／only、刪除的 assert、被註解掉的測試：零。
4. **完整測試套件**（不只 AC 測試）全數通過，避免修 A 壞 B。
5. 專案設定的 lint／型別檢查通過（偵測到才跑，可在 `.verify/config.yaml` 設定）。
6. 變更範圍檢查：diff 中動到、但沒有任何 AC 或測試涵蓋的實作檔案，列為「未受測變更」缺口。
7. 新增的 `TODO`／`FIXME`／`NotImplementedError`／空函式本體：列為缺口。
8. Codex 審查結果存在、對應目前的樹雜湊，且無未解決的 blocking 項目。
9. 所有主張都已在乾淨環境重現成功，突變分數達門檻。

**Codex 第三方測試與審查【使用者】**

- 以 `codex exec` 非互動、唯讀 sandbox 執行（不能改程式碼），輸入：規格、diff、測試、收據；輸出：JSON 結構化結果。
- 審查兩件事：
  - **審查**：程式是否真的達成每條 AC、有沒有規格沒寫到的錯誤路徑、安全問題、測試是否只是在測 mock 而非真實行為。每項標 `blocking`／`non-blocking`，附檔案行號與理由。
  - **第三方測試**：Codex 針對每條 AC 提出對抗性測試案例（邊界值、錯誤輸入、併發等），寫成建議測試檔放進 `.verify/codex-proposed/`；主 agent 必須把它們加入測試套件並跑過，或逐條附理由說明為何不適用（理由由 Codex 下一輪複審判定是否接受）。
- 審查提示詞要求「嚴格、預設不通過、找不到證據就判 blocking」，並禁止客套與小毛病，只列真正會出錯的問題。
- 主 agent 修正後重新送審，審查紀錄附在收據雜湊鏈中。【使用者】2026-12-01 變更：預設不限審查輪數，Codex 自動審查到通過為止，不設人工裁決關卡。只有在 `.verify/config.yaml` 設定 `codex.max_rounds`（正整數）時才有上限；用完仍有 blocking 才停下，列出雙方論點，由使用者以 `skillpack verify grant-round <feature>` 裁決（原設計：最多 3 輪後由使用者裁決）。
- Codex 不可用（未安裝、未登入、額度用完）時：收據標 `review-missing`，**不算綠**，不會自動降級成跳過。

**三層阻擋**

- **agent 收尾**：Claude Code Stop hook——本次工作階段動過的 feature 若非全綠，阻擋結束，並把缺口清單交回 agent 繼續處理。其他 agent 若支援可阻擋的 hook 就同樣安裝，不支援則靠下兩層。
- **git pre-commit**：有變更的 feature 收據必須全綠，且收據的樹雜湊與要 commit 的內容相符；否則拒絕 commit。`--no-verify` 可繞過（git 限制），但 CI 會擋下。
- **CI/CD**：`skillpack verify init` 產生 GitHub Actions workflow：
  - 在乾淨環境重跑完整測試套件；
  - 驗證收據雜湊鏈完整、收據樹雜湊等於 PR head、每條 AC 為 pass、Codex 審查紀錄存在且對應 head；
  - 任何一項失敗就讓 check 失敗。
  - 把這個 check 設成 branch protection 的必要檢查，需要動 GitHub 設定；`verify init` 會顯示要執行的 `gh api` 指令，經使用者確認後才執行。
  - Codex 審查在本機執行（CI 不需要 Codex 金鑰），CI 只驗證審查紀錄是否存在、是否對應目前的 commit。
- 所有攔截都附一行原因與缺口清單，避免 agent 卡死；同一缺口連續被擋 3 次，停下請使用者決定。

- **Codex 審查只因實作錯誤擋下**（【使用者】2026-12-01）：每個問題標 `kind`：`defect`（Codex 確認目前實作違反 AC／崩潰／損壞資料）才擋下；`test-gap`（目前行為已確認正確，只是測試可以更嚴格）記錄在審查收據的 `non_blocking`，`verify status` 顯示「測試可加強 N 項，不阻擋」，永不阻擋 gate。缺少或無法辨識的 kind 當成 `defect`。`codex.block_on_test_gaps: true` 恢復舊行為。測試強度仍由突變分數門檻把關。Stop hook 的訊息精簡為每個 feature 一行（例如 `verify-engine：Codex 審查擋下 3 項；需重跑：綠燈、突變、自我檢查`），逐條 AC 只在 `verify status` 列出。

### 5.6 控制台前端

**【決定】** Vite + React + TypeScript，建置後的靜態檔由 `skillpack ui` 啟動的本機 API 提供（Starlette，`mcp` SDK 已帶入相依）。只綁 `127.0.0.1`，啟動時產生一次性 token 防止其他網頁呼叫。

頁面：

1. **Catalog**：搜尋、篩選（領域、分數、信任等級、安全狀態），預覽 SKILL.md 與掃描結果，觸發 sync／discover。
2. **Bundles**：組裝 bundle、即時顯示觸發衝突、token 預估、hash 固定狀態。
3. **Inspector**：啟動 bundle，列出 agent 會看到的 tools／resources，可試呼叫。
4. **Agents**：偵測到的 agents、各自裝了哪些 bundle、安裝前 diff 預覽、安裝／移除／rollback。
5. **Receipts**：登錄過的專案清單 → feature → AC 一行一列（狀態＋「看 log」）；首頁直接顯示所有專案的紅綠總覽。
6. **Updates**：上游變更與更強候選 skill，diff 後決定是否採用（沿用 `check-updates`）。

專案登錄：`skillpack verify init` 時把專案路徑寫入 `~/.skillpack/projects.json`，控制台據此讀各專案的 `.verify/`。

### 5.7 既有儀表板處置

**【決定】** 先 commit 保存目前修改；之後把 `serve_dashboard.py`、`dashboard.html`、`assistant_hubs.py`、`academic_ops.py`、`github_pm.py` 及對應 CLI 指令（`dashboard`、`launch`、`github-sync`）移到 `extras/domain-dashboards/`，不再是主套件的一部分、不再預設安裝。`project-command-center` skill 本身保留在 registry，可照常被選進 bundle。

### 5.8 CLI 新增

- `skillpack mcp serve --bundle <name>`
- `skillpack mcp install --bundle <name> --agent claude|codex|agy|gemini|all [--native]`
- `skillpack mcp uninstall …`／`skillpack mcp rollback …`
- `skillpack verify init|red|green|status|receipt`
- `skillpack ui`

## 6. 分階段

1. **P0 MCP 核心**：bundles.yaml、`mcp_server.py`、Claude Code 與 Codex adapter、`mcp install`。完成標準：在 Claude Code 和 Codex 內實際呼叫 `list_skills`／`load_skill` 成功。
2. **P1 驗證引擎**：規格格式、JUnit 解析、紅綠燈、收據雜湊鏈、嚴格自我檢查、Codex 審查與對抗性測試、pre-commit、Claude Code Stop hook、CI workflow、`verify` bundle。完成標準：用本 repo 自己走一次完整紅→綠並產生收據；故意改弱測試、故意留下未受測變更、故意讓 Codex 找到 blocking 問題，三種情況都會在 agent 收尾、commit、CI 三層被擋。
3. **P2 控制台**：Catalog、Bundles、Agents、Receipts 四頁。
4. **P3**：Inspector、Updates、Antigravity／Gemini adapter、選配 CI 範本、儀表板移出。

本專案自己從 P0 起就照 TDD+SDD 開發：每個階段先寫 `specs/`，再走紅綠燈。

## 6.1 審查後補充的決定【決定】

1. **威脅模型**：信任的根據是「重新執行」，不是收據檔本身。agent 與使用者同一個 OS 帳號，可以改收據、重算雜湊鏈，所以收據只是一種主張。真正的保證來自兩處：本機乾淨 worktree 重跑，以及 CI 在 GitHub runner 上重跑。偽造的收據在這兩處都會失敗。`.github/workflows/verify.yml` 與 `.verify/config.yaml` 要列入 CODEOWNERS，由使用者審核修改。「核准測試修改」這類操作只能在 PR 上由使用者加 label 完成，不提供本機 API，避免 agent 自己核准。
2. **檔案和 feature 的對應**：每份 spec 的 frontmatter 寫 `paths:` glob。變更的檔案若不屬於任何 spec，算「未受測變更」缺口，會被擋下。`docs/**`、`*.md` 等可以在 `.verify/config.yaml` 的 `ignore` 中排除。
3. **雜湊基準**：收據記錄「實作檔與測試檔的內容樹雜湊」，計算時排除 `.verify/`。pre-commit 拿 staged 內容用相同方式計算後比對，CI 拿 PR head 比對。測試檔和實作檔用 config 中的 glob 區分，各語言提供預設值（例如 `tests/**`、`*_test.go`、`*.spec.ts`）。
4. **適用範圍**：只對執行過 `skillpack verify init` 的 repo 安裝 hook，不設全域 `core.hooksPath`。已存在、無法再走紅燈的測試：匯入成 `legacy` AC，不要求紅燈紀錄，改以突變測試證明測試有效（達到門檻即可轉綠）。
5. **skill 版本固定**：固定的是整個 skill 目錄樹的雜湊，包含 scripts 與 references；registry 新增欄位 `tree_hash`。第一版不提供 `allow_script_tools`，腳本只能讀取。
6. **資料位置**：registry、`bundles.yaml`、快取統一放在 `~/.skillpack/`，可用環境變數 `SKILLPACK_HOME` 覆寫。`mcp` 列為必要相依套件。
7. **Updates 頁出現前的更新方式**：`sync` 不覆寫已固定版本的內容，新版本存成 pending。用 `skillpack bundle approve <skill>` 採用新版。
8. **連續被擋 3 次**：以 feature 為單位計數，存在 `.verify/state.json`。第 3 次之後 Stop hook 讓 agent 停止，但 feature 維持紅燈，並在回覆中列出缺口交給使用者處理。commit 與 CI 的阻擋不受影響。

## 7. 留給實作者決定

- 模組內部結構、函式命名、測試組織。
- 前端元件庫與樣式（保持簡潔、支援深淺色即可）。
- JUnit XML 以外的結果格式要不要支援。
- 雜湊鏈的具體欄位格式。
- token 預估方式（沿用 `SkillDocument.estimated_tokens` 即可）。

## 8. 補充：趨勢雷達（自動找出當紅與上升中的 skills）

**【使用者】** 系統要能自動找出 GitHub 上目前當紅、或正在上升的 skills。這是原設計沒有的部分，也是難度最高的部分。

### 8.1 已查證的限制（2026-11-30 實測）

- GitHub 的 stargazer 清單已經拿不到：GraphQL 的 `stargazers` 回傳 `totalCount: 0`，REST 的 `/stargazers` 回傳 404。所以**無法回推過去的 star 曲線**，star 速度只能靠系統自己定期記錄快照。
- 拿得到的資料：
  - `forks?sort=newest` 附有每個 fork 的建立時間，因此第一次掃描就能算出最近 7 天和 30 天的 fork 數，作為冷啟動時的上升訊號。
  - `stats/participation` 提供每週 commit 數。
  - `search/repositories` 支援 `topic:`、`created:`、`pushed:` 篩選。例如 `topic:agent-skills` 約有 1 萬個 repo。
  - HN Algolia 公開 API。
- 速率限制：search 每分鐘 30 次，code search 每分鐘 10 次，core 與 GraphQL 每小時 5000 次。所有呼叫都要經過預算控制，並沿用既有的 ETag 快取。

### 8.2 候選來源（每個來源都是一個可插拔的 adapter）【決定】

| 代號 | 來源 | 取得方式 |
|---|---|---|
| S1 | topic 搜尋 | `topic:` 搜尋，topic 包含 agent-skills、claude-skills、claude-code-skills、agent-skill、codex-skills、gemini-skills、claude-plugin、claude-code-plugin；依 created 日期切成每週一段，避開單次查詢最多 1000 筆的上限；依 stars 排序 |
| S2 | 關鍵字 repo 搜尋 | 沿用既有的 `build_trending_repo_queries` |
| S3 | 程式碼搜尋 | `filename:SKILL.md` 依檔案大小分段，沿用既有程式 |
| S4 | awesome list 差異 | 比較 `sources.yaml` 中 curated 清單的 README 目前版本與 N 天前的版本，新增的 GitHub 連結算「新收錄」；同時統計每個 repo 被幾份清單收錄 |
| S5 | plugin marketplace | 程式碼搜尋 `filename:marketplace.json path:.claude-plugin`，解析其中列出的 repo |
| S6 | HN | Algolia 搜尋近 N 天內含 github.com 連結、且與 skills 相關的文章，記錄分數 |

範圍限定為 SKILL.md 格式的 skills，包含 plugin marketplace 中附帶的 skills；不收 MCP server 本身，也不收 Cursor rules。

### 8.3 訊號與評分【決定】

- **快照**：每次掃描都記錄 `trend_snapshots(repo, ts, stars, forks, watchers, open_issues, pushed_at)`。star 的 1、7、30 天差值由快照計算；歷史不足時，改用「fork 7 天新增數 × 該 repo 的 stars/forks 比例」估算，並標成「估計」。
- **當紅分數（hot）**：近 7 天 star 增量（取 log）、近 7 天 fork 增量、近 4 週 commit 數、HN 分數，四者加權。
- **上升分數（rising）**：
  - 加速度：近 7 天速率 ÷ 近 30 天平均速率。
  - 同群比較：依 repo 年齡分成 0–30 天、31–180 天、180 天以上三組，在組內計算 z-score，避免老牌大 repo 永遠排在前面。
- **skill 層級**：大型合集 repo 中的每個 SKILL.md，額外取「最後一次 commit 日期」與「近 30 天 commit 數」（只對前 N 名候選查詢，控制 API 用量）。這樣同一個 repo 裡最近有人在改的 skill 會排在前面。
- **收錄訊號**：被收錄的清單數，以及最近是否新被收錄。
- **防灌星**：拿不到 stargazer 資料，所以改用異常偵測。以下兩種情況會標為「⚠️ 可疑」並降低分數：
  - stars/forks 比例落在同群第 99 百分位以上。
  - star 暴增，但 fork、commit、issue 幾乎沒有變化。
- **標籤**：🔥 當紅（hot 前段）、📈 上升中（rising 前段且年齡小於 180 天）、🆕 新收錄（S4）、⚠️ 可疑。
- **白話說明**：每個入選項目都附一行理由與數字，例如「7 天 +420 stars（估計），是 30 天平均的 3.1 倍；新被 2 份 awesome list 收錄」，並附上原始資料連結，方便自行查證。

### 8.4 流程與整合

- `skillpack trends scan`：執行所有來源，記錄快照、計算分數。
  - 前 N 名進入既有流程：抓取 SKILL.md、安全掃描、五維評分、寫入 registry（新增 trend 欄位）、新舊 skill 比較。
  - 結果寫入 `trend_scores`。
- `skillpack trends top [--label rising|hot|new] [--json]`
- `skillpack trends schedule --daily`：在 macOS 安裝 launchd 排程，在其他系統印出 cron 設定。必須有每日排程，star 歷史才會開始累積。
- 前端新增「趨勢雷達」頁，提供各標籤的排行、理由、連結，以及「加入 bundle」按鈕，按下後走 plan、diff、apply 的確認流程。**系統絕不自動安裝。**
- 準確度驗證：等快照累積 14 天以上後，`skillpack trends backtest` 會用 14 天前的資料計算當時的 rising 排名，再對照這 14 天實際的 star 增量，算出前 20 名的命中率，並寫進報告。不能宣稱準確度高於實測的命中率。
