# P1 驗證引擎（TDD + SDD 收據）實作計畫

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal：** 在任一專案中，系統自己執行並記錄「規格 AC → 測試 → 紅燈 → 綠燈 → 突變 → 自我檢查 → Codex 審查」。收據採雜湊鏈，並在 agent 收尾、git commit、CI 三層阻擋。

**Architecture：** 新套件 `src/auto_skills_fetcher/verify/`，每個檔案只負責一件事。收據只能由驗證器寫入；agent 只能透過 MCP 工具提出主張，或要求系統執行。所有測試都在乾淨的 git worktree 中執行，worktree 由 `git stash create` 產生的快照 commit 建立。

**Tech Stack：** Python ≥3.10、標準函式庫（`ast`、`subprocess`、`xml.etree`、`hashlib`、`fnmatch`）、PyYAML、`mcp` 2.x（`from mcp.server.mcpserver import MCPServer`）、Codex CLI（`codex exec`）。

**Spec：** `docs/superpowers/specs/2026-11-30-skills-over-mcp-console-design.md` §5.5、§6.1

## Global Constraints

- 收據只能由 `verify/receipts.py` 的 `append_entry` 寫入；MCP 工具與 CLI 都不能直接寫入 pass（G7）。
- AC 編號格式為 `AC-<feature>-<n>`，`feature` 只能用 `[a-z0-9-]+`；測試名稱中寫成 `AC-x-n` 或 `ac_x_n` 都算對應（比對前先正規化）。
- 突變分數門檻預設 `0.8`，可在 `.verify/config.yaml` 的 `mutation.threshold` 調整。
- Codex 審查最多 3 輪；Codex 不可用時狀態為 `review-missing`，不算綠燈。
- 同一個 feature 連續被擋 3 次後，Stop hook 放行，但 feature 維持紅燈（§6.1-8）；計數存在 `.verify/state.json`。
- `.verify/receipts/` 進版控；`.verify/logs/`、`.verify/worktrees/` 寫入 `.verify/.gitignore`。
- 子程序的輸出一律寫入 log 檔，再計算 SHA-256；不回傳 log 全文，只回傳路徑與雜湊。
- 測試指令：`PYTHONPATH=src python3 -m unittest discover -s tests -v`。

## Review Focus

1. 測試指令本身不存在或語法錯誤（exit 非 0、沒有產生 JUnit 檔）→ 紅燈紀錄必須**拒收**。「測試壞掉」不能算成「測試失敗」，否則任何壞測試都能偽造紅燈。由 `runner` 回傳 `RunResult.error`，`red` 遇到就拒絕。
2. 規格中某條 AC 沒有任何測試對應 → 狀態為 `no-test`，不能因為整體 exit 0 就算 pass。
3. 工作目錄有未追蹤的新檔 → `git stash create` 不包含未追蹤檔，快照要加入新檔（用暫時的 index 執行 `git add -A` 後 `write-tree`），否則新寫的測試不會出現在乾淨環境裡。
4. 收據 JSONL 被手動改了其中一行 → `verify_chain` 回傳 False，所有 AC 變成 `tampered`。
5. 不是 git repo 的專案 → `verify init` 明確報錯並以結束碼 2 離開，不產生半套設定。

---

### Task A：規格、設定與雜湊（`spec.py`、`config.py`、`hashing.py`）

**Files：** 建立 `src/auto_skills_fetcher/verify/__init__.py`、`spec.py`、`config.py`、`hashing.py`；測試 `tests/test_verify_spec.py`

**Interfaces（Produces）：**
- `AC(id: str, text: str, legacy: bool)`；`Spec(feature: str, paths: list[str], acs: list[AC], file: Path)`，兩者都是 dataclass。
- `load_specs(root: Path) -> list[Spec]`：讀取 `specs/*.md`。檔頭 frontmatter 有 `feature`、`paths`；AC 行的格式是 `- [AC-<feature>-<n>] 敘述`，行尾加上 `(legacy)` 就是 legacy AC。
- `normalize_ac(s: str) -> str | None`：找出字串中的 `AC-x-n` 或 `ac_x_n`，轉成 `AC-x-n` 格式；找不到時回傳 None。`ac_x_n` 中最後一段數字前的底線視為分隔，feature 內的底線轉成 `-`。
- `features_for_path(specs, relpath: str) -> list[str]`
- `VerifyConfig` dataclass，欄位與預設值：
  - `test_command: list[str]`
  - `junit_path: str = ".verify/junit.xml"`
  - `install_command: list[str] | None`
  - `test_globs: list[str]`
  - `impl_globs: list[str]`
  - `ignore: list[str] = ["docs/**", "*.md", ".verify/**", "specs/**"]`
  - `lint_commands: list[list[str]] = []`
  - `mutation_threshold: float = 0.8`
  - `codex_model: str | None = None`
- `load_config(root: Path) -> VerifyConfig`：讀 `.verify/config.yaml`，沒寫的欄位自動偵測：
  - 有 `pyproject.toml` 或 `setup.py` → pytest：`["python3", "-m", "pytest", "-q", "--junitxml=.verify/junit.xml"]`；test_globs 為 `["tests/**", "test_*.py", "*_test.py"]`，impl_globs 為 `["**/*.py"]`。
  - 有 `package.json` → `["npx", "vitest", "run", "--reporter=junit", "--outputFile=.verify/junit.xml"]`，若 devDependencies 有 jest 就改用 jest；test_globs 為 `["**/*.test.*", "**/*.spec.*", "tests/**"]`。
  - 有 `go.mod` → `["gotestsum", "--junitfile", ".verify/junit.xml"]`。
  - 有 `Cargo.toml` → `["cargo", "nextest", "run", "--profile", "ci"]`。
- `classify(relpath, cfg) -> "test" | "impl" | "ignored"`：比對順序是 ignore → test → impl，`fnmatch` 加上 `**` 支援。
- `tree_hash(root: Path, cfg, files: list[str] | None = None) -> str`：把非 ignored 檔案依路徑排序，對每個檔案的 `path\0sha256(content)\n` 串接後算 SHA-256。`files` 為 None 時使用 `git ls-files -co --exclude-standard`。
- `files_hash(root, relpaths) -> str`：同樣算法，只算指定的檔案。

- [ ] 先寫會失敗的測試：
  - `test_load_specs_parses_acs_paths_legacy`
  - `test_normalize_ac_variants`：`"test_ac_login_1"` → `"AC-login-1"`；`"[AC-user-auth-12] x"` → `"AC-user-auth-12"`
  - `test_classify_order`
  - `test_tree_hash_ignores_verify_dir_and_is_order_independent`
  - `test_detect_pytest_config`
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task B：乾淨環境與測試執行（`snapshot.py`、`runner.py`）

**Files：** 建立 `verify/snapshot.py`、`verify/runner.py`；測試 `tests/test_verify_runner.py`

**Interfaces（Produces）：**
- `snapshot_commit(root: Path) -> str`：回傳一個 commit sha，內容等於目前的工作樹（含未追蹤但未被 ignore 的檔案）。做法：
  - 用暫時的 `GIT_INDEX_FILE`，從 `HEAD` 讀入 index，執行 `git add -A`，再 `write-tree`。
  - 用 `commit-tree -p HEAD` 建立快照 commit。
  - 不改動使用者的 index 和工作樹。
- `clean_worktree(root: Path, commit: str) -> ContextManager[Path]`：在 `.verify/worktrees/<sha8>` 執行 `git worktree add --detach`；離開時執行 `git worktree remove --force`。
- `Case(name: str, classname: str, status: "passed"|"failed"|"error"|"skipped", ac_ids: list[str])`。`ac_ids` 用 `normalize_ac` 從 `classname + name` 找出。
- `RunResult(exit_code: int, cases: list[Case], log_path: Path, log_sha256: str, error: str | None, snapshot: str, duration_s: float)`
- `parse_junit(path: Path) -> list[Case]`
- `run_tests(root: Path, cfg: VerifyConfig, *, select: list[str] | None = None, clean: bool = True) -> RunResult`：
  - `clean=True` 時先建快照與 worktree，若有 `install_command` 就先執行。
  - 執行 `test_command`，pytest 時可加 `-k` 選擇測試，其他工具忽略 `select`、事後再過濾。
  - log 寫到 `root/.verify/logs/<時間>-<sha8>.log`。
  - 沒有產生 JUnit 檔，或 exit code 不是 0/1，都設定 `error`。
- `cases_for_ac(result, ac_id) -> list[Case]`

- [ ] 先寫會失敗的測試：在 `tempfile` 中建立一個小 git repo，內含 `pyproject.toml`、`calc.py`，以及寫成 unittest 風格、pytest 也能跑的 `tests/test_calc.py::test_ac_calc_1`。測試項目：
  - `test_snapshot_includes_untracked_and_leaves_index_untouched`
  - `test_run_tests_in_clean_worktree_reports_cases_and_ac_ids`
  - `test_broken_test_command_sets_error`：test_command 設為 `["false"]`
  - `test_worktree_removed_after_run`
  - 如果 pytest 沒有安裝，就 `skipTest`。
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task C：收據雜湊鏈與狀態（`receipts.py`）

**Files：** 建立 `verify/receipts.py`；測試 `tests/test_verify_receipts.py`

**Interfaces（Produces）：**
- `append_entry(root: Path, feature: str, kind: str, data: dict) -> dict`：寫入 `.verify/receipts/<feature>.jsonl`。每行是 `{seq, ts, kind, data, prev, hash}`，其中 `hash = sha256(canonical_json(除了 hash 之外的所有欄位))`；第一筆的 `prev` 是 `"0"*64`。
  - `kind` 只能是 `red`、`green`、`mutation`、`selfcheck`、`review`、`claim`、`override` 其中之一。
- `read_entries(root, feature) -> list[dict]`
- `verify_chain(root, feature) -> bool`
- `ACState`：值為 `"pass"`、`"fail"`、`"no-test"`、`"no-red"`、`"tampered"`、`"review-blocked"` 其中之一。
- `FeatureStatus(feature, acs: dict[str, ACState], green: bool, gaps: list[str], tree_hash: str | None, mutation_score: float | None, review: str | None)`。`review` 的值為 `"pass"`、`"blocked"` 或 `"missing"`。
- `compute_status(root, spec: Spec, current_tree_hash: str) -> FeatureStatus`，判定規則：
  - 雜湊鏈不完整 → 全部 AC 為 `tampered`。
  - 某條 AC 從沒有 case 對應 → `no-test`。
  - 非 legacy 的 AC 沒有 red 紀錄，或 red 紀錄裡的 `test_files_hash` 與 green 紀錄不同 → `no-red`。
  - 最新的 green 紀錄中，該 AC 的 case 有任何一個不是 passed → `fail`。
  - 最新 review 紀錄的 `blocking` 非空 → 所有 AC 為 `review-blocked`。
  - `green` 為 True 的條件：所有 AC 都是 pass、最新 selfcheck 的 `ok` 為 True、mutation 分數 ≥ 門檻（legacy AC 必須有 mutation 紀錄）、最新 review 為 pass，而且以上紀錄的 `tree_hash` 都等於 `current_tree_hash`。
  - 任一條件不符，就在 `gaps` 寫一行中文原因。

- [ ] 先寫會失敗的測試：
  - `test_chain_valid_then_tamper_detected`
  - `test_status_no_test_no_red_fail_pass`：用假的 entries 走過各種狀態
  - `test_green_requires_matching_tree_hash`
  - `test_review_blocking_blocks`
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task D：突變測試（`mutation.py`）

**Files：** 建立 `verify/mutation.py`；測試 `tests/test_verify_mutation.py`

**Interfaces（Produces）：**
- `Mutant(file: str, lineno: int, op: str, description: str)`
- `generate_python_mutants(source: str, lines: set[int] | None) -> list[tuple[Mutant, str]]`：用 `ast` 產生突變後的原始碼，只突變 `lines` 範圍內的節點，最多 30 個。突變規則：
  - 比較運算子互換：`<` 與 `<=`、`>` 與 `>=`、`==` 與 `!=`
  - `+` 與 `-` 互換
  - `and` 與 `or` 互換
  - `return X` 改成 `return None`
  - `True` 與 `False` 互換
  - 數字常數加 1
- `run_mutation(root, cfg, files_lines: dict[str, set[int]], select: list[str]) -> dict`：在乾淨 worktree 中逐一套用 mutant 並執行測試。測試失敗，或 runner 回報 error，都算「殺死」。回傳 `{score, total, killed, survived: [Mutant 描述], unsupported: [不是 .py 的檔案]}`。
  - 遇到 `.ts`、`.js` 檔案，且 `npx stryker` 可用時，執行 stryker 並解析 `reports/mutation/mutation.json`；不可用就列入 `unsupported`。
- `changed_lines(root, base: str = "HEAD") -> dict[str, set[int]]`：解析 `git diff -U0 base` 和未追蹤的檔案；未追蹤檔案視為所有行都有變更。

- [ ] 先寫會失敗的測試：
  - `test_generates_comparison_and_return_mutants`
  - `test_only_mutates_selected_lines`
  - `test_run_mutation_scores_on_tiny_repo`：用一個沿用 Task B 寫法的小 repo；測試足夠好時分數為 1.0，測試很弱（只檢查 `is not None`）時分數小於 1。
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task E：Codex 第三方審查（`review.py`）

**Files：** 建立 `verify/review.py`；測試 `tests/test_verify_review.py`

**Interfaces（Produces）：**
- `REVIEW_SCHEMA`：JSON schema，結構為 `{verdict: "pass"|"blocked", blocking: [{file, line, issue, why}], non_blocking: [...], proposed_tests: [{ac_id, filename, content, rationale}], disputes_resolved: [{id, accepted: bool, why}]}`
- `build_prompt(spec_text: str, diff: str, tests: str, status_summary: str, prior_disputes: list[dict]) -> str`：用中文寫成嚴格的審查指示，要求預設判為不通過、找不到證據就列為 blocking、只列真正會出錯的問題、不挑小毛病，並且每條 AC 都要提出對抗性測試。
- `run_codex_review(root, spec, *, runner=subprocess.run, round_no: int) -> dict`：
  - 執行 `codex exec --sandbox read-only --skip-git-repo-check -C <root> --output-schema <tmp schema> -o <tmp out> -`，prompt 從 stdin 傳入。
  - 先用 `codex exec --help` 確認旗標；某個旗標不存在時，改成要求 Codex 在最後一行輸出 JSON，再自行解析。
  - `proposed_tests` 寫入 `.verify/codex-proposed/<feature>/`。
  - 回傳的 dict 已正規化，並加上 `round` 和 `tree_hash` 兩個欄位。
  - Codex 不存在或結束碼非 0 時，回傳 `{"verdict": "missing", "error": ...}`。

- [ ] 先寫會失敗的測試，使用假的 runner：
  - `test_parses_schema_output_and_writes_proposed_tests`
  - `test_missing_codex_returns_missing`
  - `test_prompt_contains_strict_rules_and_all_acs`
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task F：主張執行與自我檢查（`claims.py`、`selfcheck.py`）

**依賴：** Task A、B

**Interfaces（Produces）：**
- `Claim(ac_id, kind: "test"|"command"|"http"|"artifact"|"ui", spec: dict)`。各種 `kind` 的 `spec` 欄位：
  - `test`：`{"tests": [name...]}`
  - `command`：`{"argv": [...], "expect_exit": 0, "stdout_contains": str|None, "stdout_regex": str|None}`
  - `http`：`{"start": [...]|None, "url", "method", "body"|None, "expect_status", "body_contains"|None, "wait_s": 10}`
  - `artifact`：`{"path", "sha256"|None, "contains"|None, "json_schema"|None}`
  - `ui`：`{"url", "steps", "assert_selector"}`；有 playwright 時才執行，否則回傳 `unsupported`
- `execute_claim(root, cfg, claim, workdir: Path) -> dict`，回傳 `{ac_id, kind, ok, detail, log_path, log_sha256}`。必須在 `clean_worktree` 中執行，不能在 agent 的工作目錄中執行。
- `selfcheck(root, cfg, specs, base="HEAD") -> dict`，回傳 `{ok, items: [{id, ok, detail}]}`。各檢查項目：
  - `full_suite`：完整測試在乾淨環境全數通過。
  - `weakening`：diff 中新增的 `skip`、`xfail`、`.only(`、`@unittest.skip`、`pytest.mark.skip`，或測試檔中被刪掉的 `assert` 或 `expect(` 行。
  - `untested_changes`：變更的 impl 檔案不屬於任何 spec 的 `paths`。
  - `todo`：新增行中有 `TODO`、`FIXME`、`NotImplementedError`，或 Python 中函式本體只有 `pass` 或 `...`。
  - `lint`：每一個 `lint_commands` 都要 exit 0。
  - `claims`：該 feature 所有 claim 紀錄的 ok 都為真。

- [ ] 先寫會失敗的測試（`tests/test_verify_selfcheck.py`）：
  - `test_weakening_detected_on_added_skip`
  - `test_untested_change_flagged`
  - `test_todo_flagged`
  - `test_command_claim_ok_and_fail`
  - `test_artifact_claim_sha`
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task G：流程協調、阻擋、CLI 與 MCP（`engine.py`、`gates.py`、`mcp_verify.py`、修改 `cli.py`）

**依賴：** Task A 到 F

**Interfaces（Produces）：**
- `engine.red(root, feature, ac_ids) -> dict`：
  - 執行 AC 對應的測試。必須沒有 error，且每條 AC 至少有一個 case 失敗才接受。
  - 寫入 `red` 紀錄：`{ac_ids, test_files_hash, impl_hash, snapshot, log_sha256, cases}`。
- `engine.green(root, feature) -> dict`：
  - 執行該 feature 的全部 AC 測試，寫入 `green` 紀錄：`{cases, test_files_hash, tree_hash, ...}`。
  - 接著執行 mutation，寫入 `mutation` 紀錄。
- `engine.check(root, feature, sample: int | None) -> dict`：重新執行收據中的 claims 和 green 測試，可以只隨機抽 `sample` 筆。結果與收據不符時，寫入 `override`，內容為 `{tampered: true}`。
- `engine.review(root, feature) -> dict`：執行 `run_codex_review`，並寫入 `review` 紀錄；寫入前先呼叫 `state.bump_review_round`，最多 3 輪。
- `engine.status(root) -> list[FeatureStatus]`
- `gates.gate(root, mode: "stop"|"precommit"|"ci") -> (ok: bool, message: str)`：
  - `stop` 模式只檢查本次工作階段動過的 feature，也就是 `changed_lines` 中的檔案經 `features_for_path` 對應到的 feature；`precommit` 和 `ci` 模式檢查所有有變更的 feature，再加上未受測變更。
  - `stop` 模式用 `.verify/state.json` 計數，同一個 feature 被擋第 3 次後放行，但 message 中要列出缺口。
  - `ci` 模式下，`current_tree_hash` 用 HEAD 計算。
- `gates.install(root, agents=["claude"]) -> list[str]`，安裝以下內容：
  - `.git/hooks/pre-commit`：執行 `skillpack verify gate --mode precommit`；已存在的 hook 先備份成 `.bak`，再串接執行。
  - 專案的 `.claude/settings.json` Stop hook：指令為 `skillpack verify gate --mode stop --hook-json`，輸出 Claude Code Stop hook 的阻擋格式 `{"decision":"block","reason":...}`。
  - `.github/workflows/verify.yml`：checkout、設定 Python、`pip install` 本工具、執行 `skillpack verify gate --mode ci`。
  - `.github/CODEOWNERS`：加入 `.verify/config.yaml` 和 `.github/workflows/verify.yml` 兩行，擁有者用 `git config user.name` 的 placeholder，並提示使用者修改。
  - 印出設定 branch protection 的 `gh api` 指令，只印出、不執行。
- `verify.init(root)`：
  - 不是 git repo 時以結束碼 2 離開。
  - 建立 `.verify/config.yaml`（寫入偵測到的設定）、`.verify/.gitignore`、`specs/`。
  - 把現有測試匯入成 `specs/legacy.md`，每個測試檔一條 legacy AC。
  - 呼叫 `gates.install`，並把專案登錄到 `~/.skillpack/projects.json`。
- CLI：`skillpack verify init|red|green|check|review|selfcheck|status|gate|claim`。
  - `status --json` 輸出給 P2 前端使用。
- `mcp_verify.py`：提供 MCP bundle `verify`，在 `agent_mcp` 中以名稱 `skillpack-verify` 安裝，使用 `python -m auto_skills_fetcher.verify.mcp_verify`。tools：
  - `spec_import(feature, paths, acs)`：寫入 `specs/<feature>.md`
  - `submit_claim(feature, claim)`：先立即執行，再寫入 `claim` 紀錄
  - `verify_red(feature, ac_ids)`
  - `verify_green(feature)`
  - `verify_selfcheck(feature)`
  - `request_review(feature)`
  - `verify_status()`
  - 不提供任何直接寫入收據的工具。
- `skillpack mcp install --bundle verify` 必須可用：在 `bundles.yaml` 加上 `verify: {builtin: verify}`，`agent_mcp.server_command` 遇到 builtin 時改用 `mcp_verify` 模組。

- [ ] 先寫會失敗的測試（`tests/test_verify_engine.py`），在小 repo 上走完整流程：
  - 寫 spec
  - 寫測試
  - `red` 成功
  - 實作
  - `green` 成功
  - `status`：AC 為 pass；沒有 review 時 `green=False`，`gaps` 中有「Codex 審查」
  - 用假的 review 寫入 pass 後，`green=True`
  - 修改測試檔，加上 skip，再執行 `selfcheck`，結果不通過
  - `gate("precommit")` 回傳 False
- [ ] 執行測試，預期 FAIL。
- [ ] 實作。
- [ ] 執行測試，預期 PASS。

### Task H：拿本專案自己測試（dogfood）

- [ ] 在本 repo 執行 `skillpack verify init`。
- [ ] 為 P0 的 MCP 功能寫 `specs/mcp-server.md`，AC 對應既有的 `test_mcp_server` 測試，標成 legacy。
- [ ] 執行 `verify green`。
- [ ] 執行 `verify review`，實際呼叫 Codex。
- [ ] 執行 `verify status`。
- [ ] 故意在測試中加入 `skip`，確認 `git commit` 被 pre-commit 擋下；之後還原。
- [ ] 安裝 `skillpack-verify` MCP 到 claude、codex、agy。
