# P0 Skills over MCP 核心：實作計畫

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal：** 把 registry 中的 skills 依 bundle 包成 stdio MCP server，並能一鍵安裝到 Claude Code、Codex、Antigravity（agy）。

**Architecture：** 新增 `mcp_server.py`（bundle 解析 + MCP tools/resources），以及 `agent_mcp.py`（呼叫各 agent 自己的 `<cli> mcp add/remove` 指令，不直接改設定檔）。CLI 新增 `skillpack mcp serve|install|uninstall|list`。

**Tech Stack：** Python ≥3.10、官方 `mcp` SDK 2.x（`from mcp.server.mcpserver import MCPServer`；1.x 的 FastMCP 已改名）、SQLite registry（既有）、unittest。

**Spec：** `docs/superpowers/specs/2026-11-30-skills-over-mcp-console-design.md`（§5.2、§5.3、§5.4、§5.8、§6 P0）

## Global Constraints

- 只提供 registry 中 `security_passed = 1` 的 skill（spec §5.3）。
- 第一版不提供 `allow_script_tools`，腳本只能讀取，不能執行（spec §6.1-5）。
- 安裝時 MCP server 名稱一律加前綴 `skillpack-`，只動自己加的項目（spec §5.4）。
- 測試指令：`PYTHONPATH=src python3 -m unittest discover -s tests -v`。

**P0 時間限制下刻意延後**（spec 寫了但 P0 不做）：整棵目錄樹的 `tree_hash` 版本固定、`~/.skillpack` 資料搬遷、Gemini CLI adapter、diff 預覽與備份（改用各 agent 自己的 `mcp add/remove`，由 agent 管理設定檔）。

## Review Focus

1. bundle 名稱不存在 → `serve`／`install` 印出可用的 bundle 清單，並以非 0 結束碼離開，不能丟出 traceback。
2. `read_skill_file` 的 path 含 `../` 或是絕對路徑 → 拒絕存取（防止路徑穿越）。
3. pack 中有 skill 不在 registry 裡（尚未 sync）→ 略過並寫 warning 到 stderr；stdout 是 MCP 通訊用的，不可以寫入。
4. 目標 agent 的 CLI 沒安裝 → 跳過該 agent 並提示，其他 agent 照常安裝。
5. 重複安裝同一個 bundle → 先 remove 再 add，不留下重複的項目。

---

### Task 1：bundle 解析與 MCP server

**Files：**
- Create: `config/bundles.yaml`
- Create: `src/auto_skills_fetcher/mcp_server.py`
- Modify: `pyproject.toml`，在 dependencies 加入 `"mcp>=2"`
- Test: `tests/test_mcp_server.py`

**Interfaces：**
- Produces:
  - `load_bundles(path: Path) -> dict[str, dict]`
  - `resolve_bundle_skills(bundle: dict, packs_cfg: dict, db_path: Path) -> list[BundleSkill]`
  - `BundleSkill` dataclass，欄位：`name: str`、`description: str`、`skill_id: str`、`raw_content: str`、`files_dir: Path`
  - `build_server(bundle_name: str, skills: list[BundleSkill]) -> MCPServer`
  - `main(argv: list[str] | None = None) -> int`，參數：`--bundle`、`--db`、`--packs-config`、`--bundles-config`
- Consumes: `pack_manager.resolve_pack_skills(packs_cfg, pack_name)`、`pack_manager.bundle_cache_dir(db_path, skill_id)`、registry 的 `skills` 資料表（依 `name` 查詢，取 `score_total` 最高且 `security_passed=1` 的一筆）

`bundles.yaml` 格式：

```yaml
version: 1
bundles:
  academic-research: { from_pack: academic-research, description: "..." }
  project-mgmt: { from_pack: project-mgmt }
  exec-secretary-deck: { from_pack: exec-secretary-deck }
```

- [ ] **Step 1：先寫會失敗的測試** `tests/test_mcp_server.py`。用暫存 SQLite 和暫存 packs 建立兩個 skill：一個安全掃描通過，一個 `security_passed=0`。測試項目：
  - `test_resolve_skips_blocked_and_missing`：只回傳通過的那一個；不在 registry 的 skill 被略過。
  - `test_list_and_load_skill`：呼叫 server 的 `list_skills`，回傳 `[{"name", "description"}]`；`load_skill(name)` 回傳 `raw_content`。
  - `test_read_skill_file_blocks_traversal`：`read_skill_file(name, "../x")` 和 `read_skill_file(name, "/etc/passwd")` 都回傳錯誤字串；`references/a.md` 回傳檔案內容。
  - `test_unknown_bundle_exits_nonzero`：`main(["--bundle", "nope", ...])` 回傳 2，且 stderr 含有可用的 bundle 名稱。
- [ ] **Step 2：執行測試**，預期 FAIL（import error）。
- [ ] **Step 3：實作 `mcp_server.py`。**
  - Tools：`list_skills`、`load_skill`、`read_skill_file`。
  - Resource：`skill://{name}/SKILL.md`。
  - log 一律寫到 stderr。
  - `main` 結尾呼叫 `server.run()`，使用 stdio transport。
  - 把 tool 的邏輯寫成純函式，方便直接測試，不必啟動整個 MCP 協定。
- [ ] **Step 4：執行測試**，預期 PASS。
- [ ] **Step 5：Commit**，訊息 `feat: add Skills-over-MCP stdio server`。

### Task 2：Agent 安裝器與 CLI 子指令

**Files：**
- Create: `src/auto_skills_fetcher/agent_mcp.py`
- Modify: `src/auto_skills_fetcher/cli.py`，新增 `mcp` 子指令群
- Test: `tests/test_agent_mcp.py`

**Interfaces：**
- Produces:
  - `SUPPORTED_MCP_AGENTS = ("claude", "codex", "agy")`
  - `server_command(bundle: str, db: Path, packs_cfg: Path, bundles_cfg: Path) -> list[str]`：產生 `[sys.executable, "-m", "auto_skills_fetcher.mcp_server", "--bundle", bundle, …絕對路徑]`
  - `build_add_command(agent: str, name: str, cmd: list[str], scope: str) -> list[str]`
  - `build_remove_command(agent: str, name: str, scope: str) -> list[str]`
  - `install(bundle: str, agents: list[str], scope: str, runner=subprocess.run) -> dict[str, str]`：回傳每個 agent 的狀態，值為 `installed`、`skipped: <原因>` 或 `failed: <stderr>`
  - `uninstall(...)`：與 `install` 對稱
- Consumes: Task 1 的 `mcp_server` 模組路徑與參數。

各 agent 的指令：

- claude：`claude mcp add --scope user|project <name> -- <cmd...>`
- codex：`codex mcp add <name> -- <cmd...>`
- agy：`agy mcp add …`，實作前先跑 `agy mcp add --help` 確認語法

server 名稱固定為 `skillpack-<bundle>`。

- [ ] **Step 1：先寫會失敗的測試**，傳入假的 `runner`：
  - `test_build_add_command_per_agent`：claude 的指令含 `--scope user` 和 `--`；名稱是 `skillpack-academic-research`。
  - `test_install_removes_then_adds`：同一個 agent 依序收到 remove、add 兩次呼叫。
  - `test_missing_cli_is_skipped`：`shutil.which` 回傳 None 時狀態為 `skipped`，其他 agent 不受影響。
- [ ] **Step 2：執行測試**，預期 FAIL。
- [ ] **Step 3：實作 `agent_mcp.py`，並把 CLI 接上。**
  - `skillpack mcp serve --bundle X`
  - `skillpack mcp install --bundle X --agent claude|codex|agy|all [--scope user|project]`
  - `skillpack mcp uninstall …`
  - `skillpack mcp list`：列出 bundles 和每個 bundle 解析出的 skill 數量
- [ ] **Step 4：執行測試**，預期全部 PASS（包含既有的 `test_pipeline.py`）。
- [ ] **Step 5：Commit**，訊息 `feat: install Skills-over-MCP bundles into claude/codex/agy`。

### Task 3：實機驗證

- [ ] **Step 1：** 執行 `skillpack mcp install --bundle academic-research --agent all --scope user`。預期三個 agent 都是 `installed`，或明確顯示 `skipped` 的原因。
- [ ] **Step 2：** 執行 `claude mcp list`、`codex mcp list`、`agy mcp list`。預期每個都列出 `skillpack-academic-research`，claude 的狀態是 connected。
- [ ] **Step 3：** 用 MCP Python client 以 stdio 連到 server，呼叫 `list_skills`。預期回傳的 skill 數量大於 0。
- [ ] **Step 4：** 更新 README 的「Skills over MCP」段落，然後 commit。
