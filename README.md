# Auto-Skills-Fetcher（`skillpack`）

`skillpack` 是一套在本機執行的 Agent Skills（`SKILL.md`）管理工具，包含四個部分：

1. **Skills 控制台**：從 GitHub 抓取、安全掃描、評分 skills，存進本機 registry，再用網頁控制台瀏覽與管理。
2. **Skills over MCP**：把選好的 skills 組成 bundle，每個 bundle 都是一個 stdio MCP server，一個指令就能安裝到 Claude Code、Codex、Antigravity（`agy`）、Gemini CLI。
3. **TDD + SDD 驗證收據**：在任何 git 專案中，規格的每條驗收條件（AC）都要有測試、紅燈紀錄、綠燈紀錄，最後產生收據。收據沒有全綠時，agent 收尾、git commit、CI 三層都會擋下。
4. **趨勢雷達**：每天掃描 GitHub 與 HN，找出目前當紅或正在上升的 skill repos，並附上可自行查證的數字。

所有資料都放在本機的 `~/.skillpack/`，可用環境變數 `SKILLPACK_HOME` 改到其他位置。

## 架構

![Skills over MCP 架構圖](docs/images/architecture.svg)

這張圖由 archify 產生（原始互動版：`.archify/architecture-skills-over-mcp-20261130-211722/skills-over-mcp.html`），只畫出 Skills over MCP 與控制台的部分，不包含驗證引擎和趨勢雷達。完整說明見設計文件 [`docs/superpowers/specs/2026-11-30-skills-over-mcp-console-design.md`](docs/superpowers/specs/2026-11-30-skills-over-mcp-console-design.md)。

主要模組（都在 `src/auto_skills_fetcher/` 底下）：

| 模組 | 用途 |
| :--- | :--- |
| `crawler.py`、`parser.py`、`security.py` | 抓取 `SKILL.md`、檢查 YAML frontmatter、掃描可疑的 shell 指令、資料外洩與提示詞注入 |
| `scorer.py`、`matcher.py` | 五維評分、Champion–Challenger 新舊比較 |
| `registry.py` | SQLite registry |
| `mcp_server.py` | `skillpack mcp serve`：把一個 bundle 變成 MCP server |
| `agent_mcp.py` | 安裝／移除到各 agent，含備份與 rollback |
| `pinning.py` | 以整個 skill 目錄樹的雜湊固定版本 |
| `ui_server.py`、`web_dist/` | `skillpack ui` 的本機 API，以及建置好的前端檔案 |
| `verify/` | 驗證引擎、三層阻擋、`verify` MCP bundle |
| `trends/` | 趨勢雷達的來源、訊號、評分與排程 |

## 快速開始

需要 Python 3.10 以上。相依套件有 `PyYAML`、`mcp>=2`、`starlette`、`uvicorn`、`anyio`、`jsonschema`。

```bash
# 安裝（開發模式）
pip install -e .

# 建議設定 GitHub token，避免 API 速率限制
export GITHUB_TOKEN="ghp_your_token"

# 建立 registry 並下載預設 packs 的完整 SKILL.md 與附屬檔案
skillpack init
skillpack sync

# 查看狀態
skillpack status

# 開啟控制台
skillpack ui
```

不想安裝也可以直接從原始程式碼執行：

```bash
PYTHONPATH=src python3 -m auto_skills_fetcher.cli --help
```

全域選項：`--db`（registry 路徑）、`--packs-config`（`packs.yaml`）、`--sources-config`（`sources.yaml`）。

## Skills over MCP

### Bundle

Bundle 定義在 `bundles.yaml`。預設位置是 `$SKILLPACK_HOME/bundles.yaml`，第一次寫入時會從 `config/bundles.yaml` 複製一份。預設內容：

- `academic-research`、`project-mgmt`、`exec-secretary-deck`：直接沿用 `config/packs.yaml` 中同名 pack 的 skills（`from_pack`）。
- `verify`：內建的驗證工具 bundle（見下方「驗證」）。

```bash
skillpack bundle list                                   # 列出 bundles、固定版本與待更新項目
skillpack bundle create my-bundle --skills a,b,c        # 用 skill 名稱建立
skillpack bundle create my-research --from-pack academic-research --description "研究用"
skillpack bundle delete my-bundle
```

`skillpack bundle` 也接受 `--bundles-config` 指定其他 `bundles.yaml`。

每個 bundle 的 MCP server 提供：

- Tools：`list_skills`（只回傳名稱與描述）、`load_skill`（回傳完整 `SKILL.md`）、`read_skill_file`（讀取 references 等附屬文字檔，只接受相對路徑）。
- Resources：`skill://<name>/SKILL.md`。

agent 一開始只會載入名稱和描述，需要時才讀全文。

### 安裝到 agents

```bash
# 先預覽設定檔會怎麼改（不會動到任何檔案）
skillpack mcp plan --bundle academic-research --agent all
skillpack mcp plan --bundle academic-research --agent claude --json

# 安裝：顯示 diff → 備份 agent 設定檔 → 透過各 agent 自己的 CLI 註冊 skillpack-<bundle>
skillpack mcp install --bundle academic-research --agent claude
skillpack mcp install --bundle academic-research --agent all --scope project

# Claude Code 可以同時把 skills 原生複製到 ~/.claude/skills（或 ./.claude/skills）
skillpack mcp install --bundle academic-research --agent claude --native

# 移除（同樣會先備份）
skillpack mcp uninstall --bundle academic-research --agent all

# 列出 bundles 與 skill 數量
skillpack mcp list

# 直接以 stdio 執行某個 bundle（通常由 agent 自動啟動，不需要手動執行）
skillpack mcp serve --bundle academic-research
```

`--agent` 可選 `claude`、`codex`、`agy`、`gemini`、`all`。`--scope` 可選 `user` 或 `project`，只對 claude 與 gemini 有效；codex 和 agy 一律寫入使用者層級的設定。

各 agent 的 MCP 設定檔：

| Agent | 設定檔 |
| :--- | :--- |
| `claude`（Claude Code） | `--scope user`：`~/.claude.json`；`--scope project`：`./.mcp.json` |
| `codex`（OpenAI Codex） | `~/.codex/config.toml` 的 `[mcp_servers.<name>]` |
| `agy`（Antigravity） | `~/.gemini/config/mcp_config.json` |
| `gemini`（Gemini CLI） | `--scope user`：`~/.gemini/settings.json`；`--scope project`：`./.gemini/settings.json` |

`skillpack` 只會新增或移除名稱以 `skillpack-` 開頭的項目，不會動到你原有的 MCP 設定。

### 備份與 rollback

每次安裝或移除前，相關設定檔都會備份到 `$SKILLPACK_HOME/backups/<時間戳記>/`。

```bash
skillpack mcp rollback                       # 列出可用的備份
skillpack mcp rollback --backup <時間戳記>    # 還原
```

rollback 只還原備份中 `skillpack-*` 的項目，其他設定維持目前的狀態。

### 版本固定與核准更新

固定的是整個 skill 目錄樹（`SKILL.md` 加上 scripts、references）的雜湊。`sync` 不會覆寫已固定的版本，新內容會先存成待更新（pending），要經過核准才採用。

```bash
skillpack bundle pin academic-research                    # 把 bundle 內每個 skill 固定在目前的樹雜湊
skillpack bundle approve academic-research literature-review   # 採用某個 skill 的新版本並重新固定
```

## 控制台（`skillpack ui`）

```bash
skillpack ui                  # 預設 127.0.0.1:8765，會自動開啟瀏覽器
skillpack ui --port 9000 --no-open
```

- 預設只綁定 `127.0.0.1`（可用 `--host` 改變）。
- 每次啟動都會隨機產生一組 token，只經由印出的網址（`?t=...`）交給瀏覽器；每個 `/api/*` 請求都必須帶這個 token，否則回傳 401。
- 所有寫入都要先 plan（產生 diff），確認後再 apply。寫入 `bundles.yaml` 時會檢查檔案在這段期間有沒有被改過，被改過就拒絕覆寫。
- 收據是唯讀的：控制台沒有修改收據或核准測試修改的功能。

頁面：

| 頁面 | 內容 |
| :--- | :--- |
| Catalog（技能目錄） | 搜尋、篩選 registry 中的 skills，預覽 `SKILL.md` 與掃描結果 |
| Bundles（技能組合） | 建立、編輯 bundle，檢視觸發描述衝突、token 預估與版本固定狀態 |
| Trends（趨勢雷達） | 各標籤的排行、理由、原始資料連結；「加入 bundle」一樣走 plan → diff → apply |
| Agents（安裝狀態） | 偵測到的 agents、各自裝了哪些 bundle、安裝前 diff、安裝、移除、rollback |
| Inspector（MCP 檢視） | 檢視某個 bundle 對 agent 公開了哪些 tools 和 resources，並可試著呼叫 |
| Receipts（驗證收據） | 已登記專案的 feature 與 AC 狀態；可開啟原始 log，也能重新驗證（抽查或全部） |
| Updates（待更新） | 等待核准的新版本，以及分數更高的候選 skill |

前端原始程式碼在 `web/`（Vite + React + TypeScript），建置結果輸出到 `src/auto_skills_fetcher/web_dist/`，並會一起打包進 wheel：

```bash
cd web && npm install && npm run build
```

## 驗證：TDD + SDD 收據

目標是讓你不必逐行看程式，也能確定三件事：每條 AC 都有測試、測試確實有效、結果是系統自己執行出來的。

### 設定專案

```bash
cd your-project
skillpack verify init                      # 預設為 Claude Code 安裝 Stop hook
skillpack verify init --agent claude --agent codex
```

`verify init` 只能在 git repo 中執行，會：

- 建立 `.verify/config.yaml`（自動偵測測試指令、測試檔與實作檔的 glob、突變分數門檻等，可自行修改）與 `.verify/.gitignore`。
- 建立 `specs/`，並把既有測試匯入成 `specs/legacy.md` 中的 legacy AC。
- 安裝三層阻擋：git pre-commit hook、Claude Code Stop hook（寫在專案設定）、`.github/workflows/verify.yml`。
- 把 `.verify/config.yaml` 與 `.github/workflows/verify.yml` 加進 CODEOWNERS。
- 印出把 CI 設成 branch protection 必要檢查的 `gh api` 指令。這個指令只會印出、不會自動執行，請確認後自行執行。
- 把專案登記到 `$SKILLPACK_HOME/projects.json`，控制台的 Receipts 頁會讀這份清單。

其他 agent 若沒有可以阻擋收尾的 hook，就由 pre-commit 與 CI 負責阻擋。

### 規格（SDD）

每個 feature 一份 `specs/<feature>.md`。frontmatter 用 `paths:` 寫出這個 feature 涵蓋的檔案 glob，每條 AC 一行：

```markdown
---
feature: login
paths: ["src/auth/**"]
---
- [AC-login-1] 密碼錯誤時回傳 401
- [AC-login-2] 連續失敗 5 次後鎖定帳號
```

測試名稱或標題要帶上 AC 編號，例如 pytest 的 `test_ac_login_1`，或 JS 測試標題中的 `[AC-login-1]`。agent 也可以用 `verify` bundle 的 `spec_import` 工具寫入規格。

### 紅燈 → 綠燈

```bash
skillpack verify red login              # 跑 AC 測試，真的失敗才記錄紅燈
skillpack verify red login AC-login-1   # 只跑指定 AC
skillpack verify green login            # 在乾淨的 git worktree 中重跑 AC 測試，並執行突變測試
skillpack verify green login --no-mutation
```

- 紅燈時記錄測試檔雜湊、實作檔樹雜湊、commit 與 log。
- 綠燈時檢查測試檔和紅燈時是否相同；紅燈後被改過，就必須重新走紅燈。
- 同時掃描是否新增 `skip`、`xfail`、`only`，或刪除 assert 等弱化測試的改動。

### 主張（claims）

開發 agent 說「我做好了」不算證據。agent 只能提出結構化的主張，由系統自己執行：

```bash
skillpack verify claim login --ac AC-login-1 --kind command \
  --spec '{"argv": ["python3", "-m", "myapp", "--check"], "expect_exit": 0}'
```

`--kind` 可選 `test`、`command`、`http`、`artifact`、`ui`。`artifact` 的 `json_schema` 檢查需要 `jsonschema`；`ui` 需要另外安裝 Playwright，沒有安裝時會標示為不支援，不會當成通過。

### 突變測試

綠燈之後，系統會在本次 diff 改到的實作程式碼中注入小改動，例如把 `>` 改成 `>=`、改掉回傳值。對應的測試必須因此失敗；沒被抓到的改動代表測試有漏洞。

- Python 檔案用內建的 `ast` 改寫產生突變；`.ts`／`.js` 檔案在 `npx stryker` 可用時交給 Stryker。
- 突變分數未達門檻就不算綠（預設 `0.8`，在 `.verify/config.yaml` 的 `mutation.threshold` 設定）。

### 自我檢查、Codex 審查與狀態

```bash
skillpack verify selfcheck login        # 嚴格的確定性自我檢查
skillpack verify review login           # 一輪 Codex 審查（預設不限輪數）
skillpack verify check login            # 依收據重新執行所有已記錄的主張與綠燈
skillpack verify check login --sample 3 # 隨機抽 3 項重驗
skillpack verify status                 # 每個 feature 的收據狀態
```

以上指令大多支援 `--root`（專案根目錄，預設為目前的 git repo）與 `--json`。

- **selfcheck** 檢查：每條 AC 都有測試、都有紅燈紀錄、沒有弱化測試、完整測試套件全數通過、設定的 lint 通過、沒有不屬於任何 spec 的「未受測變更」、沒有新增的 `TODO`／`FIXME`／`NotImplementedError` 等等。
- **review** 以 `codex exec --sandbox read-only` 執行 Codex，Codex 不能改程式碼。審查標準是「嚴格、預設不通過」，只列真正會出錯的 blocking 問題；Codex 提出的對抗性測試會放在 `.verify/codex-proposed/<feature>/`。預設不限審查輪數：有 blocking 就修正後重新送審，自動審查到通過為止，不需要人工裁決（【使用者】2026-12-01 變更）。若想設上限，在 `.verify/config.yaml` 設定 `codex: {max_rounds: <正整數>}`；用完仍有 blocking 時才需要你在自己的終端機執行 `skillpack verify grant-round <feature>` 裁決。Codex 無法使用時標為 `missing`，不算通過。
- **只有實作錯誤才擋下**（【使用者】2026-12-01）：Codex 的每個問題都標 `kind`。`defect` 表示 Codex 確認「目前的實作」違反 AC、會崩潰或損壞資料，會擋下審查；`test-gap` 表示 Codex 檢查過目前行為正確、只是測試抓不到某種錯誤實作，只會記錄在審查收據並在 `verify status` 顯示「測試可加強 N 項，不阻擋」。沒有標 kind 或無法辨識時一律當成 `defect`。測試強度仍由突變分數門檻機械把關。想恢復舊行為（test-gap 也擋下），在 `.verify/config.yaml` 設定 `codex: {block_on_test_gaps: true}`。

### 三層阻擋

```bash
skillpack verify gate --mode stop --hook-json   # Claude Code Stop hook（由 hook 呼叫）
skillpack verify gate --mode precommit          # git pre-commit
skillpack verify gate --mode ci                 # CI；--no-rerun 可略過乾淨環境的完整測試重跑
```

| 層級 | 檢查範圍 |
| :--- | :--- |
| agent 收尾（Stop hook） | 本次工作階段動過的 feature 只要不是全綠，就阻擋 agent 結束並列出缺口。同一個 feature 連續被擋 3 次後讓 agent 停止，但 feature 仍是紅燈 |
| git pre-commit | 依 staged 內容計算 feature 狀態，並檢查未受測變更與弱化測試 |
| CI | 依 PR head 檢查，另外在乾淨環境重跑完整測試套件 |

`git commit --no-verify` 可以繞過 pre-commit，但 CI 仍會擋下。

### 信任模型

收據存在 `.verify/receipts/<feature>.json`（進版控），原始 log 在 `.verify/logs/`（不進版控，收據中記錄 log 的 SHA-256）。收據的每筆紀錄串成雜湊鏈。

不過 agent 和你使用同一個 OS 帳號，理論上可以改收據並重算雜湊鏈，所以**收據本身只是主張，信任的根據是重新執行**：本機在乾淨的 worktree 中重跑（`verify check`），CI 在 GitHub runner 上再重跑一次。偽造的收據在這兩處都會失敗。你只需要信任驗證器本身（本專案程式碼與 CI 設定），不需要相信開發 agent 或 Codex 的說法。

### `verify` MCP bundle

把驗證工具交給 agent：

```bash
skillpack mcp install --bundle verify --agent claude
```

提供 `spec_import`、`submit_claim`、`verify_red`、`verify_green`、`verify_selfcheck`、`request_review` 等工具。刻意不提供任何直接寫入收據或把結果標成 pass 的工具，所有收據都由驗證引擎根據系統實際執行的結果產生。

## 趨勢雷達

```bash
skillpack trends scan                       # 執行一次掃描（會消耗 GitHub API 額度）
skillpack trends scan --top-n 30 --days 30 --json
skillpack trends top                        # 顯示最近一次的分數
skillpack trends top --label rising --limit 20
skillpack trends schedule --daily           # 印出每日 09:00 的排程設定
skillpack trends schedule --daily --yes     # macOS：寫入 ~/Library/LaunchAgents 並以 launchctl 載入
skillpack trends backtest --days 14         # 回測 rising 排名的 precision@20
```

`trends` 子指令都接受 `--db` 指定 registry。

**來源**（可在 `config/sources.yaml` 的 `trends.sources` 開關）：

| 來源 | 做法 |
| :--- | :--- |
| topic 搜尋 | `topic:agent-skills`、`topic:claude-skills` 等，依建立日期分段，避開單次查詢 1000 筆的上限 |
| 關鍵字搜尋 | repo 關鍵字搜尋 |
| 程式碼搜尋 | `filename:SKILL.md`，依檔案大小分段 |
| awesome list 差異 | 比較清單 README 目前版本和 N 天前的版本，找出新收錄的 repo |
| plugin marketplace | 搜尋 `.claude-plugin/marketplace.json`，再解析檔案中列出的 repo |
| HN | 用 Algolia API 搜尋近期提到 GitHub skills repo 的文章 |

只保留確實含有 `SKILL.md` 的 repo。前幾名會走既有流程：抓取、安全掃描、評分、寫入 registry。

**訊號與標籤**：

- 每次掃描記錄 stars、forks、watchers、open issues、最後 push 時間的快照，star 的 7 天、30 天增量由快照計算。
- **hot（當紅）**：近 7 天 star 與 fork 增量、近期 commit 數、HN 分數加權。
- **rising（上升中）**：近 7 天速率相對於 30 天平均的加速度，並依 repo 年齡分組計算 z-score，避免老牌大 repo 永遠排在前面。
- **new（新收錄）**：最近被 awesome list 新收錄。
- **suspicious（可疑）**：stars/forks 比例異常偏高，或 star 暴增但 fork、commit 幾乎沒有變化，會被標記並降低分數。
- 每個項目都附一行白話理由和原始資料連結。

**冷啟動估計**：快照歷史不足時，用「近 7 天／30 天新增 fork 數 × 該 repo 的 stars/forks 比例」估計 star 增量，並標上「（估計）」。建立不到 14 天、又只有估計值的 repo 不計算加速度，因為 7 天和 30 天的數字來自同一批 fork，比值沒有意義。

**限制**：GitHub 已經拿不到 stargazer 清單（GraphQL 的 `stargazers` 回傳 0，REST `/stargazers` 回傳 404），所以**無法回推過去的 star 曲線**。star 速度只能靠系統自己每天記錄快照，這也是需要每日排程的原因。`backtest` 要等快照累積足夠天數後才有意義，準確度以實測的 precision@20 為準。

系統只會在控制台列出結果，絕不自動安裝任何 skill。

## 其他指令

registry 與 pack 管理的既有指令仍可使用：

```bash
skillpack show --pack academic-research
skillpack show --agent all --scope project --project-root .

skillpack discover --domain all --days 90 --min-stars 30   # 找新興的 skill repos
skillpack crawl --domain academic --dry-run                # 依領域爬取候選 skills
skillpack recommend --domain academic                      # Champion–Challenger 新舊比較
skillpack audit --agent all --scope project --registry     # 安全與提示詞注入稽核
skillpack expand --pack all --discover                     # 預覽要加入各 pack 的 skills

# 把 pack 的 skills 直接複製到 agent 的 skills 目錄（不經 MCP）
skillpack assemble --pack academic-research --agent all --scope project --fetch --prune
skillpack clean --agent all --scope project               # 只移除 skillpack 管理的 skills

# 檢查已安裝 skills 是否有上游更新或更強的候選
skillpack check-updates --agent all --scope project --show-diff
skillpack update --target ./.agents/skills --skill sprint-operations --incoming ./new/SKILL.md --decision interactive
skillpack rollback --target ./.agents/skills --skill sprint-operations
```

`assemble`、`show`、`audit`、`clean`、`check-updates`、`expand` 的 `--agent` 可選 `agy`、`claude`、`codex`、`all`，目錄如下：

| Agent | `--scope project` | `--scope global` |
| :--- | :--- | :--- |
| `agy`（Antigravity） | `<project>/.agents/skills/` | `~/.gemini/config/skills/` |
| `claude`（Claude Code） | `<project>/.claude/skills/` | `~/.claude/skills/` |
| `codex`（OpenAI Codex） | `<project>/.agents/skills/` | `~/.codex/skills/` |

預設 packs（`config/packs.yaml`）：`academic-research`（學術研究）、`project-mgmt`（專案管理）、`exec-secretary-deck`（秘書與簡報）。

## 舊版領域儀表板

PM 看板、學術研究助理、秘書簡報助理與 GitHub 唯讀同步已經移出主套件，放在 [`extras/domain-dashboards/`](extras/domain-dashboards/README.md)。`skillpack dashboard`、`skillpack launch`、`skillpack github-sync` 現在只會印出提示並以結束碼 2 離開，使用方式請見該資料夾的 README。

## 執行測試

```bash
# 主套件
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 舊版儀表板
PYTHONPATH=src:extras/domain-dashboards/src python3 -m unittest discover -s extras/domain-dashboards/tests -v

# 前端型別檢查
cd web && npm run typecheck
```
