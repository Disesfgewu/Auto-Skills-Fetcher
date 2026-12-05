---
feature: verify-engine
paths:
  - src/auto_skills_fetcher/verify/__init__.py
  - src/auto_skills_fetcher/verify/boundary.py
  - src/auto_skills_fetcher/verify/claims.py
  - src/auto_skills_fetcher/verify/cli_verify.py
  - src/auto_skills_fetcher/verify/config.py
  - src/auto_skills_fetcher/verify/engine.py
  - src/auto_skills_fetcher/verify/gates.py
  - src/auto_skills_fetcher/verify/hashing.py
  - src/auto_skills_fetcher/verify/init.py
  - src/auto_skills_fetcher/verify/mcp_verify.py
  - src/auto_skills_fetcher/verify/mutation.py
  - src/auto_skills_fetcher/verify/pytest_outcomes.py
  - src/auto_skills_fetcher/verify/receipts.py
  - src/auto_skills_fetcher/verify/review.py
  - src/auto_skills_fetcher/verify/runner.py
  - src/auto_skills_fetcher/verify/selfcheck.py
  - src/auto_skills_fetcher/verify/snapshot.py
  - src/auto_skills_fetcher/verify/spec.py
  - src/auto_skills_fetcher/verify/state.py
---
# verify-engine — TDD+SDD 驗證引擎（設計 §5.5 / §6.1）

驗證引擎本身的規格。既有測試在規格建立前已通過，全部標為 legacy：不要求紅燈紀錄，
改以突變測試證明測試有效。每條 AC 以 `tests/x.py::Class::test_name` 對應單一測試案例
（JUnit classname + name）。

## 規格、設定與雜湊（spec.py / config.py / hashing.py）

- [AC-verify-engine-1] `tests/test_verify_spec.py::SpecTests::test_load_specs_parses_acs_paths_legacy` specs/*.md 解析 frontmatter paths、AC 行與 (legacy) 標記 (legacy)
- [AC-verify-engine-2] `tests/test_verify_spec.py::SpecTests::test_normalize_ac_variants` AC-x-n / ac_x_n 各種寫法正規化為 AC-x-n (legacy)
- [AC-verify-engine-3] `tests/test_verify_spec.py::SpecTests::test_features_for_path` 變更檔案依 spec paths glob 對應到 feature (legacy)
- [AC-verify-engine-4] `tests/test_verify_spec.py::ConfigTests::test_classify_order` 檔案分類順序 ignore → test → impl (legacy)
- [AC-verify-engine-5] `tests/test_verify_spec.py::ConfigTests::test_config_yaml_overrides` .verify/config.yaml 覆寫自動偵測值 (legacy)
- [AC-verify-engine-6] `tests/test_verify_spec.py::HashingTests::test_tree_hash_ignores_verify_dir_and_is_order_independent` 樹雜湊排除 ignore 檔案且與順序無關 (legacy)
- [AC-verify-engine-7] `tests/test_verify_engine.py::FeatureHashTest::test_feature_hash_scoped_to_paths_tests_and_config` feature_hash 只涵蓋 spec paths、該 feature 測試檔與 .verify/config.yaml (legacy)
- [AC-verify-engine-8] `tests/test_verify_engine.py::FeatureHashTest::test_unrelated_edit_does_not_stale_feature_status` 無關檔案的修改不會讓 feature 收據過期；feature 自己的檔案會 (legacy)

## 收據與狀態（receipts.py）

- [AC-verify-engine-9] `tests/test_verify_receipts.py::ReceiptsTest::test_chain_valid_then_tamper_detected` 雜湊鏈完整性：手改任一筆即被偵測 (legacy)
- [AC-verify-engine-10] `tests/test_verify_receipts.py::ReceiptsTest::test_chain_detects_recomputed_hash_and_garbage` 重算非最後一筆的雜湊（後繼的 prev 對不上）或寫入垃圾行都會破壞鏈；最後一筆的保護見文末「爭議」 (legacy)
- [AC-verify-engine-11] `tests/test_verify_receipts.py::ReceiptsTest::test_append_rejects_bad_kind_feature_and_missing_fields` append_entry 拒收未知種類、非法 feature 與缺欄位 (legacy)
- [AC-verify-engine-12] `tests/test_verify_receipts.py::ReceiptsTest::test_status_no_test_no_red_fail_pass` AC 狀態 no-test / no-red / fail / pass 判定 (legacy)
- [AC-verify-engine-13] `tests/test_verify_receipts.py::ReceiptsTest::test_green_requires_matching_tree_hash` 收據 tree_hash 與目前雜湊不符即不算綠 (legacy)
- [AC-verify-engine-14] `tests/test_verify_receipts.py::ReceiptsTest::test_mutation_selfcheck_review_required` 缺突變、自我檢查或審查紀錄不算綠 (legacy)
- [AC-verify-engine-15] `tests/test_verify_receipts.py::ReceiptsTest::test_review_blocking_blocks` Codex blocking 項目讓所有 AC 為 review-blocked (legacy)
- [AC-verify-engine-16] `tests/test_verify_receipts.py::ReceiptsTest::test_failed_claim_and_override` 主張重現失敗為 fail；override tampered 讓全部 AC 為 tampered (legacy)
- [AC-verify-engine-17] `tests/test_verify_engine.py::BaselineStatusTest::test_paths_empty_spec_is_baseline_in_status` paths: [] 的 spec 是基準，狀態顯示「基準（不阻擋）」與其狀態 (legacy)

## 執行器與快照（runner.py / snapshot.py）

- [AC-verify-engine-18] `tests/test_verify_runner.py::RunnerTest::test_run_tests_in_clean_worktree_reports_cases_and_ac_ids` 在乾淨 worktree 執行測試並由 JUnit 讀出案例與 AC (legacy)
- [AC-verify-engine-19] `tests/test_verify_runner.py::RunnerTest::test_broken_test_command_sets_error` 壞掉的測試指令是 error，不是失敗 (legacy)
- [AC-verify-engine-20] `tests/test_verify_runner.py::RunnerTest::test_select_by_ac_id` 依 AC id 選取測試 (legacy)
- [AC-verify-engine-21] `tests/test_verify_runner.py::SnapshotTest::test_snapshot_includes_untracked_and_leaves_index_untouched` 快照包含未追蹤檔且不動使用者 index (legacy)
- [AC-verify-engine-22] `tests/test_verify_runner.py::ParseJunitTest::test_parse_statuses` JUnit passed/failed/error/skipped 解析 (legacy)

## 流程編排（engine.py）

- [AC-verify-engine-23] `tests/test_verify_engine.py::EngineFlowTest::test_full_red_green_review_flow_and_weakening_blocked` 紅→綠(+突變)→自我檢查→審查完整流程，弱化測試被擋 (legacy)
- [AC-verify-engine-24] `tests/test_verify_engine.py::EngineFlowTest::test_red_rejects_broken_suite_and_unknown_ac` 壞掉的套件與未知 AC 不能當紅燈 (legacy)
- [AC-verify-engine-25] `tests/test_verify_engine.py::EngineFlowTest::test_check_detects_tampered_green` 抽查重跑與收據不符時記錄 tampered (legacy)
- [AC-verify-engine-26] `tests/test_verify_engine.py::EngineFlowTest::test_review_rounds_capped_and_missing_not_recorded` 設定 `codex.max_rounds: 3` 時審查最多 3 輪（輪數由收據計算，不存在 state.json）；Codex 不可用不記錄、不佔輪數、不算通過 (legacy)
- [AC-verify-engine-27] `tests/test_verify_engine.py::PerTestTokenTest::test_class_and_function_tokens_map_single_case` legacy AC 的 file::Class::test 與 file::test 只對應單一案例 (legacy)
- [AC-verify-engine-28] `tests/test_verify_engine.py::PerTestTokenTest::test_file_only_token_keeps_file_wide_mapping` 只寫檔名的 legacy AC 仍對應整個檔案 (legacy)
- [AC-verify-engine-29] `tests/test_verify_engine.py::PerTestTokenTest::test_select_terms_use_test_name_for_per_test_token` 單一測試的 legacy AC 以測試名稱選取 (legacy)
- [AC-verify-engine-30] `tests/test_verify_engine.py::FeatureMutationConfigTest::test_max_mutants_from_config_and_excluded_recorded` mutation.max_mutants 設定生效，no-mutate 排除項記入收據 (legacy)

## 突變測試（mutation.py）

- [AC-verify-engine-31] `tests/test_verify_mutation.py::GenerateTest::test_generates_comparison_and_return_mutants` 產生比較、運算、回傳、布林、數字突變且皆為合法 Python (legacy)
- [AC-verify-engine-32] `tests/test_verify_mutation.py::GenerateTest::test_only_mutates_selected_lines` 只突變指定（變更）行 (legacy)
- [AC-verify-engine-33] `tests/test_verify_mutation.py::GenerateTest::test_skips_module_level_statements` 略過模組層級敘述（常數、import、類別屬性） (legacy)
- [AC-verify-engine-34] `tests/test_verify_mutation.py::GenerateTest::test_skips_print_and_logging_keyword_args` 略過 print / logging 呼叫的關鍵字參數 (legacy)
- [AC-verify-engine-35] `tests/test_verify_mutation.py::GenerateTest::test_spreads_sites_across_file` 突變點平均分散在整個檔案 (legacy)
- [AC-verify-engine-36] `tests/test_verify_mutation.py::GenerateTest::test_no_mutate_pragma_excludes_and_reports` # verify: no-mutate 的行被排除並回報 (legacy)
- [AC-verify-engine-37] `tests/test_verify_mutation.py::GenerateTest::test_caps_at_30` 預設上限 30 個突變 (legacy)
- [AC-verify-engine-38] `tests/test_verify_mutation.py::ChangedLinesTest::test_diff_and_untracked` 變更行取自 git diff 與未追蹤檔 (legacy)
- [AC-verify-engine-39] `tests/test_verify_mutation.py::RunMutationTest::test_run_mutation_scores_on_tiny_repo` 強測試殺死全部突變、弱測試留下存活者 (legacy)
- [AC-verify-engine-40] `tests/test_verify_mutation.py::RunMutationTest::test_mutant_budget_is_shared_across_files` 突變預算在檔案間共享 (legacy)
- [AC-verify-engine-41] `tests/test_verify_mutation.py::RunMutationTest::test_broken_baseline_reports_error` 基準測試失敗時回報錯誤、不計分 (legacy)
- [AC-verify-engine-42] `tests/test_verify_mutation.py::RunMutationTest::test_erroring_mutant_counts_as_killed` 讓執行崩潰的突變算被殺死 (legacy)
- [AC-verify-engine-43] `tests/test_verify_mutation.py::RunMutationTest::test_mutants_also_run_tests_that_import_the_module` 突變也跑 import 該模組的測試檔 (legacy)
- [AC-verify-engine-44] `tests/test_verify_mutation.py::RunMutationTest::test_pragma_excluded_mutants_listed` run_mutation 回報 no-mutate 排除的突變 (legacy)
- [AC-verify-engine-45] `tests/test_verify_mutation.py::ImportingTestsTest::test_finds_tests_importing_module` 找出以各種 import 形式匯入模組的測試檔 (legacy)

## 自我檢查與主張（selfcheck.py / claims.py）

- [AC-verify-engine-46] `tests/test_verify_selfcheck.py::SelfcheckTest::test_weakening_detected_on_added_skip` 新增 skip 被判為弱化 (legacy)
- [AC-verify-engine-47] `tests/test_verify_selfcheck.py::SelfcheckTest::test_weakening_detected_on_deleted_assert` 刪除 assert 被判為弱化 (legacy)
- [AC-verify-engine-48] `tests/test_verify_selfcheck.py::SelfcheckTest::test_untested_change_flagged` 未受測變更被列為缺口 (legacy)
- [AC-verify-engine-49] `tests/test_verify_selfcheck.py::SelfcheckTest::test_todo_flagged` 新增 TODO 被列為缺口 (legacy)
- [AC-verify-engine-50] `tests/test_verify_selfcheck.py::SelfcheckTest::test_full_suite_broken_command_fails` 完整套件指令壞掉時自我檢查失敗 (legacy)
- [AC-verify-engine-51] `tests/test_verify_selfcheck.py::ClaimTest::test_command_claim_runs_in_clean_worktree_not_cwd` command 主張在乾淨 worktree 執行 (legacy)
- [AC-verify-engine-52] `tests/test_verify_selfcheck.py::ClaimTest::test_unknown_kind_rejected` 未知主張種類被拒 (legacy)

## Codex 審查（review.py）

- [AC-verify-engine-53] `tests/test_verify_review.py::ReviewTests::test_pass_with_blocking_is_downgraded_to_blocked` pass 但有 blocking 時降為 blocked (legacy)
- [AC-verify-engine-54] `tests/test_verify_review.py::ReviewTests::test_missing_codex_returns_missing` Codex 不存在回 missing (legacy)
- [AC-verify-engine-55] `tests/test_verify_review.py::ReviewTests::test_prompt_contains_strict_rules_and_all_acs` 審查提示含嚴格規則與所有 AC (legacy)

## 三層阻擋與安裝（gates.py / init.py / mcp_verify.py）

- [AC-verify-engine-56] `tests/test_verify_gates.py::StopGateTest::test_changed_feature_blocks_then_releases_after_three` Stop hook 擋下非綠 feature，連續 3 次後放行並列出缺口 (legacy)
- [AC-verify-engine-57] `tests/test_verify_gates.py::StopGateTest::test_session_files_from_transcript_limit_scope` Stop hook 只看本工作階段編輯的檔案 (legacy)
- [AC-verify-engine-58] `tests/test_verify_gates.py::PrecommitGateTest::test_untested_change_blocks` pre-commit 擋下未受測變更 (legacy)
- [AC-verify-engine-59] `tests/test_verify_gates.py::PrecommitGateTest::test_green_matching_staged_content_passes_and_stale_blocks` pre-commit 以 staged 內容比對收據 (legacy)
- [AC-verify-engine-60] `tests/test_verify_gates.py::PrecommitGateTest::test_ci_uses_head` CI 以 HEAD 內容比對收據 (legacy)
- [AC-verify-engine-61] `tests/test_verify_gates.py::FeatureScopedGateTest::test_stop_ignores_unrelated_edit_after_green` Stop hook 不因無關檔案修改而判收據過期 (legacy)
- [AC-verify-engine-62] `tests/test_verify_gates.py::FeatureScopedGateTest::test_precommit_unrelated_staged_file_does_not_stale_feature` pre-commit 不因無關 staged 檔案而判收據過期 (legacy)
- [AC-verify-engine-63] `tests/test_verify_gates.py::FeatureScopedGateTest::test_baseline_feature_never_gates` 基準 feature 不在 stop / pre-commit / CI 阻擋 (legacy)
- [AC-verify-engine-64] `tests/test_verify_gates.py::WorkflowBranchTest::test_workflow_and_protection_target_origin_default_branch` CI workflow 與 branch protection 指向 origin 預設分支 (legacy)
- [AC-verify-engine-65] `tests/test_verify_gates.py::WorkflowBranchTest::test_default_branch_falls_back_to_main` 沒有 origin/HEAD 時預設分支為 main (legacy)
- [AC-verify-engine-66] `tests/test_verify_gates.py::InstallTest::test_install_merges_settings_and_chains_existing_hook` 安裝合併既有設定、串接既有 pre-commit、冪等 (legacy)
- [AC-verify-engine-67] `tests/test_verify_gates.py::InstallTest::test_codeowners_owner_comes_from_origin_remote_not_user_name` CODEOWNERS 擁有者取自 origin remote (legacy)
- [AC-verify-engine-68] `tests/test_verify_gates.py::InstallTest::test_installed_precommit_blocks_real_commit` 安裝後的 pre-commit 真的擋下 commit (legacy)
- [AC-verify-engine-69] `tests/test_verify_engine.py::InitTest::test_init_creates_config_legacy_hooks_and_registers` init 建立設定、legacy 規格、hooks 並登錄專案 (legacy)
- [AC-verify-engine-70] `tests/test_verify_engine.py::InitTest::test_init_refuses_non_git_dir` init 拒絕非 git 目錄且不寫入任何檔案 (legacy)
- [AC-verify-engine-71] `tests/test_verify_engine.py::InitGitignoreTest::test_init_ignores_codex_proposed_and_writes_max_mutants` init 忽略 codex-proposed/ 並寫入 mutation.max_mutants (legacy)
- [AC-verify-engine-72] `tests/test_verify_engine.py::InitGitignoreTest::test_init_creates_baseline_legacy_spec` init 建立的 legacy 規格為基準（paths: []） (legacy)
- [AC-verify-engine-73] `tests/test_verify_gates.py::McpVerifyTest::test_tools_have_no_receipt_writer` verify MCP 沒有寫收據的工具 (legacy)
- [AC-verify-engine-74] `tests/test_verify_gates.py::McpVerifyTest::test_submit_claim_rejects_free_text` MCP 拒收自由文字主張 (legacy)

## 突變缺口補測（既有行為的特性測試）

下列測試在對應實作之後才補上，用來關閉突變測試找到的缺口（存活突變）。它們描述的是既有行為，
無法誠實地先紅燈，因此同樣標為 legacy；有效性以「殺死原本存活的突變」證明。

- [AC-verify-engine-75] `tests/test_verify_gates.py::CliCommandsTest::test_red_positional_feature_keeps_ac_list` `red <feature> AC…` 的位置參數是 feature，不會被當成 AC (legacy)
- [AC-verify-engine-76] `tests/test_verify_gates.py::CliCommandsTest::test_claim_passes_structured_claim_and_exit_code` `verify claim` 把結構化主張交給引擎，依結果回 0/1，非法 JSON 回 2 (legacy)
- [AC-verify-engine-77] `tests/test_verify_gates.py::CliCommandsTest::test_status_exit_code_is_one_until_green` `verify status` 有非綠 feature 時結束碼為 1，全綠為 0 (legacy)
- [AC-verify-engine-78] `tests/test_verify_gates.py::CodeownersFallbackTest::test_codeowner_falls_back_to_sanitized_user_name_then_owner_placeholder` origin 非 GitHub 時 CODEOWNERS 擁有者退回清理後的 user.name，清理後為空則用 @OWNER 佔位 (legacy)
- [AC-verify-engine-79] `tests/test_verify_gates.py::GitEnvIsolationTest::test_git_listing_ignores_inherited_git_redirect_vars` 以 git 內容計算雜湊時忽略繼承的 GIT_DIR / GIT_INDEX_FILE (legacy)
- [AC-verify-engine-80] `tests/test_verify_mutation.py::ImportingTestsTest::test_relative_imports_match_only_the_module` 相對匯入只在真的匯入該模組時才算（`from . import mod`），`from .other import x` 不算 (legacy)

## Codex 第 1 輪審查修正（先紅燈再實作）

- [AC-verify-engine-81] JUnit classname 為簡短形式（`test_calc.CalcTest`，tests/ 不是 package 時）也能唯一對應到測試檔，使該測試檔納入 feature 雜湊；名稱有歧義時不對應任意檔案
- [AC-verify-engine-82] 函式內定義的類別，其類別屬性同樣不突變（方法本體仍突變）
- [AC-verify-engine-83] 位於 `src/` 的測試檔中，相對匯入 `from .other import calc` 不算匯入 `src/pkg/calc.py`；`from .pkg import calc` 算
- [AC-verify-engine-84] 同一行多個 assert 刪掉其中一個也判為弱化（以 assert 數量而非行數計算）
- [AC-verify-engine-85] Codex 回傳格式不合的 blocking（字串、非物件元素）保留為 blocking 並讓 verdict 降為 blocked，不會被靜默丟棄
- [AC-verify-engine-86] 安裝 pre-commit 時若已有 pre-commit.bak，串接的是本次被替換的 hook（另存檔），重新安裝仍串接同一份
- [AC-verify-engine-87] `verify status --json` 的結束碼與文字模式相同：有非綠（非基準）feature 時為 1

## Codex 第 2 輪審查修正（先紅燈再實作）

- [AC-verify-engine-88] 簡短 classname 同時符合根目錄與子目錄的同名測試檔（`test_calc.py` 與 `tests/test_calc.py`）時不指定單一檔案，feature 雜湊涵蓋所有候選檔
- [AC-verify-engine-89] legacy `file::test` token 只對應模組層級的測試函式，不對應同名的類別方法
- [AC-verify-engine-90] 計算 assert 數量時忽略註解與字串中的 assert，不能用註解或字串補足被刪掉的斷言

## Codex 第 3 輪審查修正（先紅燈再實作；審查輪數已用完，待使用者裁決）

- [AC-verify-engine-91] Python 測試檔以 AST 計算斷言數（assert 敘述與 assert*/expect 呼叫），三引號多行字串中的 assert 不能補足被刪掉的斷言；selfcheck 比對工作樹，pre-commit gate 比對 staged 內容（`git show :path`）與 HEAD，CI gate 比對 HEAD 與 base，不以工作樹代替
- [AC-verify-engine-92] 以 AC 選取測試時，`-k` 前綴碰撞多跑到的未選取案例（AC-calc-1 選到 test_ac_calc_10）失敗不影響結果與結束碼；突變測試的 baseline 與 mutant 判定共用同一套選取邏輯

## 審查輪數上限改為可設定（【使用者】2026-12-01 變更，先紅燈再實作）

使用者決定不設人工裁決關卡：預設不限制 Codex 審查輪數，自動審查到通過為止；只有在 `.verify/config.yaml`
設定 `codex.max_rounds` 時才有上限。

- [AC-verify-engine-93] codex.max_rounds 未設定或為 null 時不限制審查輪數，verify review 不因輪數拒絕；設為正整數時，已用輪數 ≥ 上限 + 裁決數才拒絕（訊息寫出 `codex.max_rounds` 與 `skillpack verify grant-round <feature>`）；`verify init` 產生的設定含 `codex.max_rounds: null`
- [AC-verify-engine-94] codex.max_rounds 非正整數（0、負數、字串、小數、布林、清單）時設定錯誤（`load_config` 拋出 ValueError），`verify review` 回報設定錯誤且不呼叫 Codex

## Codex 第 5 輪審查修正（先紅燈再實作）

- [AC-verify-engine-95] gate 判斷測試檔屬於哪些 feature 時，讀取的是要驗證的版本與舊版本中的 AC 編號：pre-commit 讀 staged 內容與 HEAD，CI 讀 HEAD 與 base，stop 讀工作樹與 HEAD；在任一版本拿掉 AC 編號、刪除測試檔或只在工作樹加上 AC 編號，都不能改變 gate 的對象
- [AC-verify-engine-96] 紅燈要求每條 AC 有失敗的案例且沒有任何 `error` 案例（setup／fixture／崩潰），即使結束碼是 1 且同一條 AC 另有失敗案例；綠燈同樣把 `error` 視為未通過
- [AC-verify-engine-97] `verify review` 只從雜湊鏈完整的收據計算審查輪數：被改過但仍可解析的收據（改最後一筆的 hash、把 blocked 的審查改成 pass 而不重算雜湊）一律拒絕審查，不呼叫 Codex（有沒有設定上限都一樣）
- [AC-verify-engine-98] `verify review` 從資格檢查到寫入 `review` 收據之間持有該 feature 的檔案鎖（`.verify/logs/locks/<feature>.lock`，與 grant-round 共用）；同時進行的第二個審查直接拒絕、不呼叫 Codex，輪數不會超過上限；審查結束或失敗後鎖會釋放

## Codex 第 6 輪審查修正（先紅燈再實作）

`paths:` 逐一列出 verify/ 下的檔案而不用 `verify/**`：規格的 paths 不支援排除語法，`ruling.py` 只屬於
verify-ruling（由它的測試覆蓋），不再同時算進 verify-engine 的突變範圍；verify/ 新增檔案時要明確加進某個 spec。

- [AC-verify-engine-99] 收據檔或其目錄無法讀取（權限不足等 FileNotFoundError 以外的 OSError）時，`read_entries` 拋出錯誤而不是當成空收據（`Path.exists()` 會把權限錯誤當成不存在，不能用來判斷）；`verify_chain` 回 False、`compute_status` 全部 tampered、`verify review` 拒絕且不呼叫 Codex；計算雜湊時無法讀取的檔案同樣拋錯，只有不存在的檔案略過；`verify review` 的檔案鎖本身無法取得時也拒絕、不呼叫 Codex；`verify selfcheck` 遇到無法讀取的收據時拒絕；只有 FileNotFoundError 可以略過：雜湊清單中的路徑是目錄或父路徑是檔案（IsADirectoryError／NotADirectoryError）、gate 讀取測試檔 AC 編號（工作樹、index、commit）時的任何其他讀取錯誤都要拋出，不能當成檔案不存在
- [AC-verify-engine-100] `specs/` 目錄或 `.verify/config.yaml` 無法讀取時，`load_specs` 拋出 OSError、`load_config` 拋出 ValueError（`verify review` 回報設定檔錯誤、不呼叫 Codex；gate 不會因此變成「沒有規格」而放行）；只有不存在時才是沒有規格／預設設定；路徑存在但不是目錄（`specs`、`.verify` 是一般檔案，或 `.verify/receipts` 是檔案、`.verify/config.yaml` 是目錄）同樣是錯誤，只有 FileNotFoundError 才算不存在；index 與 commit 中的路徑也套用同樣規則：要讀檔的位置是目錄（tree／子模組）是 IsADirectoryError、要當目錄的位置是檔案（含父路徑是檔案）是 NotADirectoryError，只有路徑真的不存在才是不存在；gate 本身出錯時一律擋下（fail closed）：Stop hook 的 `--hook-json` 輸出 block 決定並附上精簡的錯誤原因，pre-commit／CI 的結束碼為 2
- [AC-verify-engine-101] 收據每一筆的結構與型別都要檢查（seq 為整數、ts/prev/hash 為字串且 hash 為 64 位十六進位、kind 為已知種類、data 為物件且含該種類必填欄位與正確型別，例如 review.blocking 為清單、mutation.score 為 0–1 的有限數或 null）；任何格式錯誤（含過深的巢狀 JSON）`verify_chain` 都回 False、絕不拋出其他例外，`read_verified_entries` 拋 ValueError，`compute_status` 視為 tampered，`verify review` 與 grant-round 拒絕；`append_entry` 拒收型別不符的資料；claim 紀錄的 `claim` 欄位不是物件也不會讓 `latest_claims` 崩潰；數值先檢查型別再比較，整數不轉成浮點數（例如 score=10**400 是格式錯誤，不會拋出 OverflowError）
- [AC-verify-engine-102] `mutation.max_mutants` 是所有語言共用的預算：JavaScript／TypeScript（Stryker）的結果與 Python 突變一起以輪流分配決定每個檔案的配額，再以決定性的方式挑選要計入的 Stryker 結果；總數永遠不超過 max_mutants，混合專案中兩種語言都分得到突變；分配先在語言之間輪流（再在同一語言的檔案之間輪流），只要預算不少於語言數，每種有可評估突變的語言至少分到一個名額；預算少於語言數時依語言名稱順序（javascript 先於 python）各給一個；單一語言時與原本的檔案輪流分配相同
- [AC-verify-engine-103] 任何語言都先在乾淨 worktree 跑 baseline 測試，baseline 壞掉或失敗時回報錯誤、不計分（JS 專案也不會跑 Stryker）；Stryker 執行失敗且沒有報告時是錯誤，不是「不支援」；沒有評估任何突變（沒有目標檔、全部排除、全部不支援）時分數為 null 並附錯誤，綠燈與狀態都不算通過（舊收據的 total=0、score=1.0 也不算）；沒有變更行時（例如已 commit）改為突變該 feature 的整個檔案；Stryker 只採用這次執行寫出的報告：執行前先刪除可能隨快照帶入的舊 `reports/mutation/mutation.json`，結束碼不是 0 時一律是錯誤、不計分（即使有報告）
- [AC-verify-engine-104] pre-commit gate 從 index（staged）讀取規格、`.verify/config.yaml` 與收據（含決定雜湊範圍的收據案例），CI gate 從 HEAD 讀取；工作樹中未 staged／未 commit 的修改（把收據改成全綠或改壞、刪掉 AC、降低突變門檻）不影響 gate 結果；「是否已初始化」同樣依要驗證的版本與舊版本判斷（pre-commit：index 與 HEAD；CI：HEAD 與 base；工作樹只能讓 gate 更嚴格），未 staged 地刪除 `.verify` 不能繞過；自動偵測（pyproject.toml、package.json、go.mod、Cargo.toml）也讀同一個版本；pre-commit／CI 在乾淨 worktree 重跑完整測試時，pre-commit 跑 index（staged）建成的版本、CI 跑 HEAD，不以工作樹（含未 commit 或未追蹤的檔案）的快照代替，也不改動使用者的 index
- [AC-verify-engine-105] `.verify/state.json` 的 stop-block 計數在全域檔案鎖（`.verify/logs/locks/state.lock`）內讀改寫，以同目錄的唯一暫存檔加 rename 原子寫入；同時執行的多個 gate 不會遺失計數，寫入失敗時保留舊檔且不留下暫存檔
- [AC-verify-engine-106] `.verify/config.yaml` 的 `mutation.threshold` 必須是 0–1 的有限數（NaN 會讓任何分數都通過）、`mutation.max_mutants` 必須是正整數、`junit_path` 必須是專案內的相對路徑（絕對路徑或 `..` 會讓同時進行的執行讀到彼此的報告）、`mutation` 必須是物件；否則 `load_config` 拋出 ValueError；`threshold` 為極大整數（10**400）時是設定錯誤而非 OverflowError；明確寫 `null` 一律是設定錯誤，只有下列鍵允許 null：`install_command`（沒有安裝步驟）、`codex.model`／舊式 `codex_model`（使用 Codex 預設模型）、`codex.max_rounds`（不限審查輪數）；`mutation`、`codex` 必須是物件，`lint_commands` 必須是指令清單
- [AC-verify-engine-107] Stryker 報告格式錯誤（頂層不是物件、files／mutants 型別不對、突變不是物件、行號不是整數）時 `parse_stryker_report` 拋出 ValueError；突變測試回報錯誤、不計分，不會崩潰；每個突變的欄位型別都檢查（status、mutatorName、replacement 為字串，location.start.line／column 為整數），即使該行不是突變目標；解析時任何非預期的例外（TypeError、KeyError、AttributeError）也回報為錯誤、不計分；依 Stryker 報告格式，`status`、`mutatorName`、`location.start.line` 與 `location.start.column` 是必要欄位，缺少或為 null 都是格式錯誤（不使用預設值）；`replacement` 是選填欄位（Stryker 報告可以省略），但若出現就必須是字串，null 也是格式錯誤；先驗證整份報告（每個檔案項目、每個突變，不論是否為突變目標）再篩選目標檔案，非目標檔案的格式錯誤同樣是錯誤
- [AC-verify-engine-108] pre-commit／CI gate 解析 `git diff` 時會還原被 git 以引號跳脫的檔名（非 ASCII、tab 等），這類檔案的未受測變更與測試弱化同樣會被擋下；還原檔名只用一個共用函式（`selfcheck.git_unquote`，gates 與突變測試的變更行也用它）：`\NNN` 八進位視為位元組、`\t \n \" \\` 等還原、已是 Unicode 的字元原樣保留，最後以 UTF-8（surrogateescape）解碼

## Codex 只因實作錯誤擋下（【使用者】2026-12-01 變更，先紅燈再實作）

使用者決定：Codex 審查只有在「目前的實作確實有錯」時才擋下；「測試可以更嚴格」的意見記錄但不阻擋。
測試強度仍由突變分數門檻機械把關（不變）。

- [AC-verify-engine-109] Codex 的每個問題都帶 `kind`：`defect`（Codex 重現／確認目前實作違反 AC、崩潰或損壞資料）或 `test-gap`（Codex 已確認目前行為正確，只是 AC 的測試抓不到某種錯誤實作）；schema 要求 kind，提示要求只有確實檢查過目前行為正確時才標 `test-gap`、不確定時一律 `defect`；缺少或無法辨識的 kind（含非物件的問題）一律當成 `defect`。有 `defect` 時 verdict 為 blocked；只有 `test-gap` 時 verdict 為 pass，test-gap 以原 kind 記錄在審查收據的 `non_blocking`，並算作通過的審查（審查輪數重新起算）；blocking 與 non_blocking 兩個清單中的每個問題都依 kind 判定：任何 `defect`（含缺少或無法辨識的 kind）不論放在哪個清單都會擋下，只有 `test-gap` 可以不阻擋；最終 verdict 只由分類後的問題決定（有任何阻擋的問題就是 blocked，否則 pass），不看 Codex 回傳的 verdict 字串或問題放在哪個清單；唯一例外是 Codex 回傳 blocked 但完全沒有列出問題，視為格式錯誤，維持 blocked 並記錄一筆 defect
- [AC-verify-engine-110] `.verify/config.yaml` 的 `codex.block_on_test_gaps` 預設 false；設為 true 時恢復舊行為（test-gap 也列為 blocking、verdict 為 blocked）；不是布林值時設定錯誤；`verify init` 產生的設定含 `block_on_test_gaps: false`；明確寫 `block_on_test_gaps: null` 也是設定錯誤（只有沒有這個鍵才用預設值 false）
- [AC-verify-engine-111] `verify status` 從最新的審查收據計算 test-gap 數量，顯示「測試可加強 N 項，不阻擋」；有 test-gap 的 feature 仍可全綠，stop／pre-commit gate 不因此阻擋；沒有 test-gap 時不顯示
- [AC-verify-engine-112] Stop hook 的訊息每個未全綠的 feature 只有一行（例如 `- verify-engine：Codex 審查擋下 3 項；需重跑：綠燈、突變、自我檢查`），未通過的 AC 只計數（`N 條 AC 未通過`）不逐條列出，並提示逐條 AC 見 `verify status`；pre-commit／CI 仍列出詳細內容

## Codex 第 7 輪審查修正（先紅燈再實作）

- [AC-verify-engine-113] 主張（claim）中的時間參數（`timeout_s`、`wait_s`）必須是 0–86400 秒的有限數（不是布林、字串、NaN、無限大或 10**400 這種極大整數）；不合法時該主張失敗並在 detail 寫出參數名稱，不會讓驗證器崩潰；每一種主張的所有參數（test 的 tests、command 的 argv／expect_exit／stdout_contains／stdout_regex、http 的 url／method／expect_status／start／body_contains、artifact 的 path／sha256／contains／json_schema、ui 的 url／assert_selector／steps，以及 timeout_s／wait_s）都在檢查相依套件（例如 playwright）或執行任何動作之前驗證，錯誤訊息寫出參數名稱；所有列舉型參數先檢查型別再比對（claim kind、http method 必須是 GET／HEAD／POST／PUT／PATCH／DELETE／OPTIONS、ui step action），型別錯誤不會變成 TypeError；ui 的每個 step 依 action 檢查必要參數：click、wait 需要 selector，fill 需要 selector 與 value（value 可為空字串），goto 需要 http(s) url，press 需要 selector、key 可省略但出現時必須是非空字串，未知 action 是錯誤；錯誤訊息寫出 `steps[i].<參數>`；command 的 expect_exit 必須在 -255..255；所有公開入口（`run_claims`、`engine.submit_claim`、verify MCP 的 submit_claim、CLI `verify claim`）都在建立快照、worktree、執行 install_command 或寫入任何收據之前先驗證全部主張的參數：不合法的主張回報寫出參數名稱的錯誤、什麼都不執行、不留下收據；同一批中合法的主張照常執行且順序不變；路徑類參數（artifact 的 path）在驗證階段就檢查安全性：必須是非空字串、不含 NUL、不是絕對路徑（POSIX、磁碟代號、UNC）、沒有 `..` 片段且正規化後仍在 worktree 內；`stdout_regex` 最長 1000 字元，編譯時的 re.error、RecursionError、OverflowError、MemoryError 都是參數錯誤；驗證本身絕不拋出例外：任何非預期的例外都視為不合法的主張（「參數驗證失敗」），各公開入口一律不執行、不記錄；非字串的 feature／ac_id 直接拒絕；驗證器同時檢查 ac_id（非空字串、可正規化為 AC 編號、最長 200 字元）與 feature（[a-z0-9-]+、最長 100 字元）；各公開入口除了交給驗證器之外不碰原始輸入（不做查詢、不格式化、不 str()），執行前的任何例外都轉成「主張不合法，未執行也未記錄」（fail closed）；驗證器以私有的 `_UNSET` 表示「沒有 feature 參數」，明確傳入 None 或非字串的 feature 一律不合法（engine.submit_claim 不會在驗證前查詢規格）；共用參數（timeout_s、wait_s）對每一種主張都先驗證，再依種類的參數白名單拒絕該種類不使用的鍵（例如 command 主張帶 wait_s 也是錯誤）：test：tests、timeout_s；command：argv、expect_exit、stdout_contains、stdout_regex、timeout_s；http：body、body_contains、expect_status、method、start、timeout_s、url、wait_s；artifact：contains、json_schema、path、sha256、timeout_s；ui：assert_selector、start、steps、timeout_s、url、wait_s；argv 與 start 的每個字串不得含 NUL，artifact 的 json_schema 必須是合法的 JSON Schema（以 jsonschema 的 check_schema 檢查），兩者都在快照與 install 之前拒絕；`run_claims` 解析 root 時的 OSError 也視為「未執行」的結果，不外拋

## Codex 第 9 輪審查修正（先紅燈再實作）

- [AC-verify-engine-114] 收據、git／diff 輸出與 Claude 對話紀錄（JSONL）只以 `\n` 分行（原始碼行號則只認 `\n`、`\r\n`、`\r`，與 Python `ast` 一致），不使用 `str.splitlines()`：JSON 字串或程式碼中的 U+0085、U+2028、U+2029、`\x0b`、`\x0c`、`\x1c`–`\x1e` 不會把一筆收據拆成兩行（剛寫入的收據不會被誤判為竄改），也不會讓 diff 的變更行號錯位

## Codex 第 12 輪審查修正（先紅燈再實作）

- [AC-verify-engine-115] 邊界保證（`boundary.py`）：(1) 輸入關卡——每個公開入口（verify MCP 的每個 `*_impl` 與工具、CLI 的每個 `cmd_*`、engine 的 red／green／submit_claim／selfcheck／review／check、`gates.gate`）都由同一個 `public_entry` 包住：先驗證識別字參數（feature：[a-z0-9-]+ 最多 100 字元；ac_id：可正規化的 AC 編號、最多 200 字元；ac_ids：AC 編號清單、最多 1000 個；claim kind：最多 50 字元的字串；gate mode：stop／precommit／ci；root／project_root：最多 4096 字元、不含 NUL 的路徑）再執行其他程式；任何例外都不外拋，而是轉成失敗結果：結果型入口回 `{"ok": false, "error": …}`，gate 回 `(False, 訊息)`，CLI 回結束碼 2 並在 stderr 印出一行錯誤（Stop hook 的 `--hook-json` 則輸出 block 決定、結束碼 0）；這些失敗出口的錯誤訊息一律只有一行：所有空白與換行字元（含 `\r`、`\x85`、U+2028 等 Unicode 換行）都壓成單一空格（gate 的失敗訊息與 hook 的 block reason 亦同）；CLI 每個子指令以一個純函式把 argparse 參數正規化成最終的識別字（例如 `red --feature f X` 的位置參數 X 視為 AC 編號），由關卡整組驗證後指令本體才只讀這組結果；verify MCP 的 submit_claim（impl 與工具）連同 claim 內層的 ac_id、kind（必須是 test／command／http／artifact／ui）一起在 resolve_root 與其他任何程式之前驗證；每種出口只有一個失敗建構函式（`boundary.fail_exit`），Stop hook JSON 只由 `boundary.hook_json`／`hook_block` 寫出，其他模組不得自行組 hook 決定或以 return 2／exit(2) 結束（AST 測試強制）；參數不合法時什麼都不執行、不寫入收據或規格。(2) 輸出關卡——規則只有一條：每則訊息有「總字元上限」（截斷記號「…」也算在內），表中有列行數者另有「行數上限」（「還有 N 行未顯示」的提示也算一行）；上限在訊息的建構處套用（`bound_limit`：`_err`、`_Fail` 與 execute_claim／run_claims 的 detail、`_item`、review 正規化、`append_entry`、FeatureStatus 的 gaps／summary 在加入或指定時、gate 結果、CLI 的 print 與 Stop hook JSON），因此直接呼叫建構函式與每一條提早返回的路徑也都受限；上限值見下表（與 `boundary.LIMITS` 相同，測試會比對兩者）；CLI 的 print 以整則訊息計算上限：所有參數以 `sep` 連接後加上 `end`（自訂的 sep／end 都算在上限內），合計不超過 CLI printed message 的上限，最後恰好一個換行（`end` 以換行結尾時）寫在上限之外；CLI 的 `--json` 輸出是一整份 JSON，不做整則截斷（以免破壞 JSON），其中每個字串依 result string 上限。(3) 組訊息時仍以 `config.safe_repr`／`safe_text` 避免格式化本身出錯；AST 掃描測試禁止 verify/ 中任何 `!r`，以及使用者可見訊息與 `return` 中的 f-string 直接內插不受信任的變數；engine 自己回傳的錯誤（`_err`）同樣壓成一行（例如含換行的設定檔錯誤），CLI 只印出一行

  | 輸出 | 總字元上限 | 行數上限 |
  | --- | --- | --- |
  | result string | 500 | — |
  | claim failure detail | 500 | 20 |
  | gate message | 20000 | 200 |
  | CLI printed message | 2000 | — |
  | Stop hook JSON string | 4000 | 40 |
  | receipt data string | 2000 | — |
  | FeatureStatus gap/summary | 500 | — |
  | selfcheck item detail | 2000 | 50 |
  | review finding string | 2000 | — |


## Codex 問題分級加入 hardening（【使用者】2026-12-02 變更，先紅燈再實作）

使用者決定：只有真正的 gate／正確性缺陷才擋下；只是「對刻意構造或格式錯誤的輸入不夠強韌」的問題記錄下來、不阻擋。

- [AC-verify-engine-116] Codex 每個問題的 `kind` 是 `defect`、`test-gap`、`hardening` 三者之一（schema 列舉三者）；缺少或無法辨識的 kind 一律當成 `defect`（fail closed）。審查提示逐字寫入 hardening 的定義：問題只有在格式錯誤、刻意構造或惡意構造的輸入，或環境故障（例如 argv 含 NUL、schema 型別錯誤、無法讀取的路徑、多行錯誤訊息）時才會發生，**且**後果只限於較差的錯誤訊息、未捕捉的例外／非零結束碼，或在拒絕前多做了工作；凡是可能讓任何 gate 在不該通過時回報通過／全綠、遺失或損壞收據或使用者資料、削弱雜湊鏈或審查本身、執行非預期的東西，或在一般合法輸入上出錯者，都不是 hardening，仍是 `defect`
- [AC-verify-engine-117] verdict 只由 `defect` 決定；`codex.block_on_test_gaps` 為 true 時 test-gap 也擋下，新的 `codex.block_on_hardening`（程式預設 false；不是布林值、含 null 都是設定錯誤；`verify init` 寫入 false）為 true 時 hardening 也擋下，兩個開關各自只影響自己的種類；不阻擋的 hardening 以原 kind 記錄在審查收據的 non_blocking，收據另記 `hardening` 數量
- [AC-verify-engine-118] `verify status` 與 gate 輸出以一句短語顯示「強韌度可加強 N 項，不阻擋」（與「測試可加強 N 項，不阻擋」並列）；全綠的 feature 在 gate 通過訊息中每個 feature 一行，未全綠的 feature 附在原本那一行，Stop hook 訊息仍是每個 feature 一行；沒有 hardening 時不顯示；stop、pre-commit、CI 三種模式都一樣，不論 gate 通過或擋下（例如另一個 feature 或未受測變更造成擋下），每個 feature 的測試可加強／強韌度可加強提示都會出現（stop 仍是每個 feature 一行）；CLI 出口也一樣：`gate --hook-json` 在通過時只要訊息不只一行（有提示、缺口或放行說明）就以 systemMessage 輸出，真的沒有可說的才不輸出；擋下時提示包含在 block reason 中；不加 `--hook-json` 時通過印到 stdout、擋下印到 stderr，提示都在其中
- [AC-verify-engine-119] pre-commit／CI／selfcheck 的測試弱化檢查在 git 無法讀取要比較的版本（例如 `git show` 失敗）時 fail closed：該檔案列為「無法讀取要比較的版本，無法驗證斷言數，視為未通過」，弱化檢查不通過，不得改用逐行 diff 計數而放行；原始碼無法解析時才使用逐行 diff 計數
- [AC-verify-engine-120] Codex 提出的測試寫入 `.verify/codex-proposed/<feature>/` 時，檔名重複（同一批或磁碟上已有的檔案）就改用新的名稱並重新檢查，直到沒有衝突為止，以獨占建立方式寫入，絕不覆寫另一個提案；回傳清單中的檔名與 SHA-256 與磁碟上的內容一致
- [AC-verify-engine-121] 收據不截斷會被重播的證據：claim 的 claim（kind／spec）、ac_id、kind，green 與 red 的 cases，red 的 ac_ids 中任何字串超過收據字串上限（2000 字元）時 `append_entry` 直接失敗，不會截斷後寫入；主張在 validate_claim（執行任何東西之前）就以一行錯誤拒絕無法原樣儲存的參數（spec 內任何字串或鍵超過上限）；只供顯示的欄位（例如 detail、reason）仍照上限截斷；不變式只有一條，由 `boundary.storable` 實作、validate_claim 與 `append_entry` 共用：被重播的欄位不經過 `bound`，原樣（JSON 來回後逐位元組相同）儲存，否則在執行前就拒絕——字串或鍵超過 2000 字元、非字串的鍵、超過 1000 位數的整數、NaN／無限大、巢狀超過 64 層、非 JSON 型別都不可儲存；可儲存的值（例如 minimum: 10**80、16 層 properties 的 schema）原樣寫入並可重播；只接受確切的 JSON 型別（str 鍵的 dict、list、str、int、有限的 float、bool、None），tuple、set、bytes、子類別一律拒絕；`append_entry` 最後再以型別嚴格的比較確認 JSON 來回後的重播欄位與傳入值相同（tuple ≠ list、True ≠ 1），否則失敗
- [AC-verify-engine-122] git 讀取失敗絕不當成「不存在」：判斷版本是否存在只用一個共用函式 `snapshot.rev_exists`——git 能解析回 True，只有 git 明確回報不存在（結束碼 1 且 stderr 為空，例如尚無任何 commit 的 HEAD、第一個 commit 的 HEAD~1）才回 False，其他任何結果（權限錯誤、損壞的 repo、git 無法執行）都拋出錯誤；gate 判斷 HEAD（`_has_head`）、CI 的 base（HEAD~1 與 merge-base）、測試檔各版本的 AC 讀取（`file_versions`）與快照都使用它，讀取失敗時 gate 以一行原因擋下；selfcheck 讀取未追蹤檔與待查 TODO 檔時，只有檔案已不存在才略過，其他讀取錯誤一律拋出
- [AC-verify-engine-123] pre-commit、CI 與 stop／selfcheck 的變更檔案集合來自完整的清單（`git diff --name-status -z --no-renames`），文字 hunk 只附加在其上：空的新檔、二進位檔、只改權限、改名（拆成刪除＋新增）與刪除都會進入 feature 選擇與未受測變更的檢查，不會變成「沒有變更的 feature」；未受測變更只用一個共用判斷（`selfcheck.untested_files`，gate 與 selfcheck 共用），任何狀態（A、M、D、T 與 git 可能輸出的其他字母）都納入，刪除一個沒有 spec 涵蓋的實作檔也是未受測變更
- [AC-verify-engine-124] 路徑不在 POSIX 上改寫：只有平台自己的分隔字元（`os.sep` 不是 `/` 時）才換成 `/`，反斜線是合法檔名字元（例如 `pkg\calc.py`），spec paths 比對、feature 雜湊（工作樹與 git 版本）與突變報告都原樣使用；`verify green` 遇到 spec paths 中沒有對應任何檔案的樣式時直接報錯，不會把空集合當成雜湊。安全檢查（artifact 路徑、junit_path、Codex 提案檔名）仍把反斜線當成分隔字元，只會更嚴格；「對應到檔案」是指檔案存在於實際受測的版本（工作樹快照）：仍在 index 但已從工作樹刪除的檔案不算，`_git_files` 會扣除這些檔案，雜湊與未對應檢查用同一份清單
- [AC-verify-engine-125] verify/ 中所有 git 呼叫都經過同一個 `snapshot.git_run`／`git_run_bytes`：輸出一律以位元組讀取、不做換行轉換（檔名中的 CR、LF、tab、引號原樣保留），再以 UTF-8 加 surrogateescape 解碼——非 UTF-8 的檔名可完整還原（os.fsencode 得到原本的位元組），不會被丟棄或取代；diff_status、`_git_files`、雜湊與 feature 選擇都看到相同的名稱；AST 測試確保沒有其他地方直接以 subprocess 執行 git；非 UTF-8 檔名只有一套規則：轉成位元組時一律用 `boundary.path_bytes`（UTF-8 加 surrogateescape，即原本的位元組；UTF-8 檔名的位元組與先前完全相同，既有收據的雜湊不變），工作樹與 git 版本的雜湊、日誌都用原本的位元組；要儲存或顯示成文字時（結果、終端機輸出、Stop hook JSON、收據中只供顯示的欄位）以 `display_text` 可逆地跳脫，每個無法解碼的位元組顯示為 `\xNN`；會被重播的收據欄位（`storable`）拒絕含這類字元的字串；整個流程（雜湊、feature 選擇、pre-commit／CI／stop gate、green、selfcheck、status）遇到這類檔名都不會拋出未捕捉的例外，也不會略過檔案而回報通過
- [AC-verify-engine-126] 解析後的 YAML／JSON 中明確寫出的「假值」或型別錯誤絕不默默換成預設值：`.verify/config.yaml` 與 spec frontmatter 只有在文件真的是空的（只有空白與註解）時才視為沒有設定；最上層是 null、false、0、[]、''、純量或清單一律是錯誤（gate 以一行原因擋下）；spec 的 `paths` 不寫或寫 `[]` 才是基準，null、false、0、''、物件或含非字串項目都是錯誤（打錯字不會讓 feature 變成不阻擋的基準）；`feature` 若出現必須是非空字串；Codex 輸出缺少 blocking／non_blocking 或為 null、'' 時視為格式錯誤（不是通過），其他錯誤型別的值視為 defect；verify MCP 的 spec_import 的 paths 必須是清單；「文件是空的」由 YAML 解析器本身判斷（沒有任何文件節點，或只有內容為空的 `---`），不用自己切行：YAML 也把 U+0085、U+2028、U+2029 當換行，`# 註解\u0085null` 是明確的 null；BOM 加註解仍是空文件；多份文件、明確的 null（null、~、--- null）與 YAML 語法錯誤都是錯誤
- [AC-verify-engine-127] glob 與檔名比對不受換行影響：`**` 與 `**/` 以可跨換行的字元類別比對，整個樣式以 `\A…\Z` 錨定（`a.py\n` 不符合 `a.py`）；檔名含 \n、\r、開頭或結尾的換行、U+2028 時，match_glob、impl／test 分類、spec paths 的 feature 選擇、feature 雜湊的檔案清單、未受測變更與 pre-commit／CI gate 都一樣看得到；init 判斷既有測試檔的樣式同樣以 fullmatch 比對
- [AC-verify-engine-128] 用來比對、雜湊或選檔的值不經過顯示用的 safe_text／display_text／bound 等截斷或跳脫函式：glob 的字元類別（例如超過 200 或 1000 字元的 `[...]`）原樣交給 fnmatch 轉成正則，`]` 開頭、`!` 否定、範圍、反斜線、`&&`／`~~`／`||` 的比對結果都與 fnmatch.fnmatchcase 相同，impl_globs 與 spec paths 用這種樣式時 pre-commit 與 CI gate 都看得到變更；selfcheck 回傳項目中的 log_path／log_sha256／snapshot、收據檔路徑（`.verify/receipts/<feature>.jsonl`）、claim 記錄檔路徑（含 AC 編號與 kind 的前 60 個安全字元）與 spec 匯入寫出的 AC 編號都原樣使用、不截斷、不跳脫（收據中會重播比對的欄位原樣保存；其餘只供顯示的欄位依 AC-115 的上限截斷後才寫入，收據雜湊鏈涵蓋的是寫入後的內容，這些欄位之後不再拿來與重跑結果比對）
- [AC-verify-engine-129] 檔名寫進以行為單位的規格格式時可以原樣讀回：init 產生的 `specs/legacy.md` 中，只有由 ASCII 英數字、`_`、`.`、`/`、`-` 組成且有副檔名的測試檔名維持原本 `` `tests/x.py` `` 的可讀格式，其他檔名（含 \n、\r、U+2028、U+0085、反引號、空白、開頭／結尾空白或任何非 ASCII 字元）都寫成反引號內的 JSON 字串（只含 ASCII，不會斷行）；解析器解碼後 legacy_target 的路徑與原檔名完全相同（JSON 字串後可再接 `::Class::test` 指定單一測試）；spec 匯入對含 \r 或 \n 的 AC 敘述與標題直接拒絕，接受的敘述讀回後與輸入完全相同
- [AC-verify-engine-130] 每個寫規格的地方（spec 匯入、init 的 `specs/legacy.md`）寫入前都先用真正的規格解析器讀回，feature、paths、標題（spec 匯入未給標題時為 feature 名稱）、AC 編號、AC 敘述、legacy 旗標與 legacy 目標全部與預期完全相同才寫入，否則拒絕並說明原因、不寫檔也不覆寫既有檔案，絕不悄悄改寫：spec 匯入在寫入前先拒絕含 \n、\r 的敘述與標題，也拒絕以 `(legacy)` 標記結尾（任何大小寫，標記前後可有空白）的敘述與標題，敘述與標題都用同一個判斷函式；敘述或標題開頭結尾有空白時拒絕；paths 原樣經 YAML 引號寫入（開頭結尾空白、引號、`#`、`: `、開頭的 `-` 或 `*` 都原樣讀回）；匯入永遠不能建立 legacy AC
- [AC-verify-engine-131] 突變測試挑選「匯入某模組的測試檔」時，每個 import 都先解析成完整的模組路徑，只有完全相同才算：相對匯入（`from . import calc`、`from .calc import x`、`from .. import calc`、`from ..pkg.calc import x`）依測試檔自己所在的目錄與點數（level）解析成專案內的路徑，`from .other.calc import x`、層級不對的 `..calc`、兄弟套件中同名的 `calc`、爬出專案根目錄的匯入都不算；絕對匯入（`import pkg.calc`、`import pkg.calc as c`、`from pkg import calc`、`from pkg.calc import x`）因為匯入根目錄（sys.path，例如專案根目錄、`src/` 或套件目錄）要到執行時才知道，無法靜態決定，所以只對這一種形式保守處理：名稱等於模組從任一層目錄算起的完整路徑（`src/pkg/calc.py` 的 `src.pkg.calc`、`pkg.calc`、`calc`）才算，`other.calc`、`pkg2.calc`、`pkg.calc.sub` 都不算；`__init__.py` 代表套件本身，只有匯入該套件（`import pkg`、`from pkg import x`、`from . import x`）才算
- [AC-verify-engine-132] 測試案例所在的檔案一路保留到雜湊：JUnit 的 testcase `file`／`filepath` 屬性，沒有時繼承最近一層 testsuite／testsuites 的 `file`／`filepath`，解析時轉成專案內的相對 POSIX 路徑（`./` 去掉；在測試執行目錄之下的絕對路徑轉成相對路徑；其他絕對路徑、含 `..` 或空字串一律不採用），存進 Case 與收據的 cases（沒有時不寫這個欄位，舊收據照常驗證；有時必須是字串），feature 雜湊因此涵蓋這個測試檔——只靠 `file` 定位的測試檔在綠燈後被改空，收據就過期、feature 不再全綠；最新綠燈中通過的 AC 測試若既沒有可用的 `file`、classname 也對不到受檢版本（工作目錄、index 或 commit）中的任何檔案，該測試檔沒有納入雜湊，這條 AC 判為 fail 並列出缺口（legacy AC 的測試檔本身在受檢版本中時除外）
- [AC-verify-engine-133] gate 選 feature 與 feature 雜湊用同一個定義：變更的檔案只要在某 feature 雜湊涵蓋的檔案集合中（spec paths、收據案例以 classname 路徑或 JUnit `file` 指到的測試檔、legacy 目標、`.verify/config.yaml`），就選到那個 feature——選取時直接呼叫 feature_files，並分別用受檢版本與舊版本（stop：工作目錄與 HEAD；pre-commit：index 與 HEAD；CI：HEAD 與 base）的已驗證收據判斷，所以刪除、改名或改收據都藏不住；任一版本的收據無法讀取或雜湊鏈壞掉時直接選到該 feature（fail closed）；測試名稱由 reporter 動態產生、檔案內文沒有 AC 代號時，把該測試檔改空或刪除，stop、pre-commit、CI 三個 gate 都會擋下
- [AC-verify-engine-134] 測試案例的身分是（file、classname、name），由同一個函式（runner.case_identity／same_case）決定：legacy AC 指名 `tests/a/test_calc.py`（整檔、`::test`、`::Class::test`）時，案例有 `file` 就必須完全等於這個路徑，才再比對 class 與測試名稱；沒有 `file` 時，classname（不論是 `tests.a.test_calc` 這種完整模組路徑，或 `test_calc`、`a.test_calc` 這種較短的寫法）必須在受檢版本的檔案中唯一對到這個檔案才算（AC-136），否則不算（fail closed，該 AC 沒有測試而列出缺口）——因此只有 `tests/b/test_calc.py` 的同名案例通過時，這條 AC 不會通過；抽查重驗以同一個身分比對收據與重跑的案例，同名但不同檔的案例各自比對，舊收據沒有 `file` 時與所有同名案例比對且狀態都必須相同
- [AC-verify-engine-135] legacy AC 指名的測試檔是滿足它的唯一途徑，案例取得 AC 編號或對應到收據案例的每一條路徑都用同一套身分規則（hashing.case_in_target／runner.same_case）：(1) 案例從自己的名稱或 classname 得到的 AC 編號，若不在 legacy 目標檔中就移除；(2) legacy 標註只加給在目標檔中的案例；(3) 狀態計算時，收據中帶這個 AC 但不在目標檔的案例（包括修正前寫下的收據）不算數，沒有其他案例就列為缺口；(4) 抽查重驗比對「收據案例 對 重跑案例」是不對稱的：只有沒有 `file` 的舊收據案例可對到任何檔案的同名案例，收據有 `file` 而重跑沒有時，重跑的 classname 必須在該版本檔案中唯一對到同一個檔案，否則視為不符；(5) 因此 reporter 在 `tests/b` 產生名為 test_ac_calc_1 的測試時，指名 `tests/a/test_calc.py::test_ac_calc_1` 的 AC 不會通過；claim 只能讓 AC 失敗、不能讓它通過，所以不是滿足途徑
- [AC-verify-engine-136] 案例在哪個檔案只由一個函式決定（hashing.resolve_case_file）：有 `file` 且該檔存在於受檢版本就是它；沒有 `file` 時，classname 在受檢版本的檔案中只對到一個檔案才是它（classname 的根目錄未知，所以 `tests.a.test_calc` 同時對到 `tests/a/test_calc.py` 與 `vendor/tests/a/test_calc.py` 時算不明確）；對不到或不明確就是「不在任何檔案」。legacy 目標比對、狀態缺口、抽查重驗與 legacy 標註都呼叫它，「在目標檔」就是解析結果等於目標路徑，因此只有 `vendor/tests/a/test_calc.py` 時指名 `tests/a/test_calc.py` 的 AC 不會通過，目標檔不存在時也不會通過，不明確的案例列為缺口；feature 雜湊對不明確的案例涵蓋所有候選檔（只會讓收據更早過期）
- [AC-verify-engine-137] 變更檔案的名稱一律不從 patch 標頭解析：完整清單來自 `git diff --name-status -z --no-renames`，每個檔案的 hunk 另外用 `git diff ... -- :(literal)<path>` 取得（selfcheck.diff_files，selfcheck、pre-commit、CI 與突變測試的變更行都用它），所以結尾空白、tab、U+2028、開頭空白，以及看起來像 `+++ b/`、`--- a/`、`@@`、`diff --git` 的檔名，hunk 都對到正確的檔案，測試弱化（例如加上 pytest.skip）在 pre-commit 與 CI 都會被擋下

## 爭議（開發者對 Codex 審查意見的反駁，請審查者裁決）

- **r1-b2（receipts.py:258，AC-verify-engine-10「改最後一筆並重算雜湊不會被偵測」）**：重現屬實，但這是任何
  沒有外部錨點的雜湊鏈的性質，不是實作錯誤：最後一筆之後沒有後繼的 `prev` 可對照，鏈本身在數學上無法偵測。
  能放錨點的地方（`.verify/state.json`、`~/.skillpack`）都在同一台機器、同一個 agent 可寫的檔案系統上，
  放了只是多一個要一起改的檔案，反而給出假的安全感；而且切換 git 分支（收據不同）會讓本機錨點誤判為竄改。
  最後一筆的實際保護來自：收據檔進版控（`.verify/receipts/*.jsonl`，任何改動都在 diff / PR 中可見）、
  `.verify/config.yaml` 與 CI workflow 由 CODEOWNERS 把關，以及 CI 在乾淨環境重跑完整測試（gate --mode ci）。
  因此我把 AC-10 的敘述改成與實作相符（「非最後一筆」），不宣稱鏈能做到它做不到的事。可重現證據：
  `tests/test_verify_receipts.py::ReceiptsTest::test_chain_detects_recomputed_hash_and_garbage` 證明非最後一筆被偵測。
- [AC-verify-engine-138] 統一 diff hunk 中即使有上下文行（相鄰 hunk 合併、`diff.interHunkContext` 或 `-U3`），新增行的行號仍精確對應新檔、刪除行的行號仍精確對應舊檔；使用者的 git diff 設定不能改變解析結果。
- [AC-verify-engine-139] 統一 diff hunk 內沒有前導空白的空行也算上下文行，舊檔與新檔行號都前進；每個 hunk 依標頭宣告的舊／新行數精確消耗（省略行數視為 1，檔尾無換行標記不計數），行數不足、超出或內容格式錯誤時解析必須失敗並讓呼叫端擋下，不得回傳錯誤座標；解析用的 git diff／log／show 輸出不受使用者、系統或儲存庫設定影響，包括 diff.suppressBlankEmpty、diff.interHunkContext、diff.noPrefix、diff.mnemonicPrefix、diff.relative、diff.context、diff.algorithm、diff.indentHeuristic、diff.renames、diff.orderFile、diff.external、diff.srcPrefix／dstPrefix、diff.ignoreSubmodules、diff.submodule、diff.wsErrorHighlight、diff.colorMoved、color.diff／ui、core.quotePath 與 log.showSignature／decorate／mailmap／follow／diffMerges。hunk 行數用完後只接受新的 @@ 標頭；任何多出的內容（包括以 +++ 或 --- 開頭的行）、截斷的 hunk 或第二組檔頭都視為解析失敗並擋下。

- [AC-verify-engine-140] 變更行證據不再讀 git 的 patch 文字，而是以 `git cat-file` 取得的原始內容（不套用 textconv、filter、.gitattributes 或任何 diff 設定）與工作樹內容自行比對；core.bigFileThreshold、.gitattributes 的 -diff／binary／diff 驅動、textconv 都不能讓變更行消失；受檢的測試或實作檔無法以 UTF-8 解碼時擋下而不是當成沒有變更。
- [AC-verify-engine-141] Python 測試檔的停用構造（skip／xfail／skipTest／importorskip／SkipTest／pytestmark 等，含 import 別名、空白、換行、註解與 getattr 常數字串）以 AST 比對前後完整檔案的數量，增加即視為測試弱化；版本無法解析時以 diff 行正規表示式保護，無法讀取時擋下。其他語言的正規表示式允許符號間空白。
- [AC-verify-engine-142] 停用構造依 import 的完整來源判定，涵蓋 pytest／_pytest／unittest 任一子模組及其別名；自我檢查在乾淨環境跑完整測試時，被 skip／xfail 的案例若其測試檔或測試設定檔（conftest.py、pytest.ini 等）有變更，即判為測試弱化，不論用什麼寫法造成；未變更測試檔中的既有停用案例仍可保留。
- [AC-verify-engine-143] 同名在不同作用域或之後重新綁定時，只要任一綁定指向停用構造就計入（寧可多算），作用域遮蔽與重新賦值不能讓停用構造消失。
- [AC-verify-engine-144] 任何綁定方式（型別註記賦值、解包、海象運算子、for／with／推導式目標、預設參數等）都會累加別名來源，值運算式中出現的任一停用來源都計入。分析只追蹤源自 pytest／_pytest／unittest 的名稱並限制長度，對本儲存庫所有測試檔在數秒內完成。
- [AC-verify-engine-145] 從 pytest／_pytest／unittest（含子模組）萬用匯入時，所有停用名稱都視為可能來源；以裸名稱使用的停用構造照樣計入。
- [AC-verify-engine-146] pre-commit 預設在暫存區有測試檔或測試設定檔（conftest.py、pytest.ini 等）變更時，於乾淨環境重跑暫存版本的測試，變更測試檔中被 skip／xfail 的案例一律擋下，不論用什麼寫法造成；getattr 的常數名稱是停用名稱時不論接收者都計入。只有明確指定 --no-rerun 時才僅用靜態分析（盡力而為，非保證）。
- [AC-verify-engine-147] XPASS 判定以完整案例 ID 比對 pytest 輸出（含空白、「 - 」、「::」、Unicode 的參數化 ID），無法對應任何案例的 XPASS 視為錯誤擋下。
- [AC-verify-engine-148] XPASS／XFAIL 由驗證器自帶的 pytest 外掛直接記錄每個案例的完整 nodeid 與結果，以完全相等比對案例；不再解析 pytest 的文字輸出，任何參數化 ID（含「 - 」、「]」、Unicode 行分隔字元）都不影響判定；外掛紀錄缺漏或對不上案例時擋下。
- [AC-verify-engine-149] pytest 外掛以獨立的暫存模組透過環境變數載入（PYTEST_PLUGINS），任何包裝指令（make、tox、shell 腳本）啟動的 pytest 都會記錄；不把驗證器原始碼放進受測程序的 PYTHONPATH，乾淨環境重跑只載入受檢版本的程式碼；每個案例必須有一致且完整的 setup／call／teardown 紀錄，缺漏或與 JUnit 不符即擋下。pytest 內建 subtests 的報告另外記錄，不視為重複階段；失敗的 subtest 使案例失敗；外掛載入後即移除自身環境變數，測試啟動的子程序不會寫入外層紀錄。
- [AC-verify-engine-150] 乾淨環境重跑時，子程序的 PYTHONPATH 移除所有指向原始儲存庫或驗證器原始碼的路徑（含 pre-commit hook 注入的路徑），只載入受檢版本；每個案例必須恰有一筆 setup 與 teardown 紀錄、setup 通過才有 call，JUnit 狀態必須與失敗發生的階段一致；紅燈只接受測試本體（call）的失敗，fixture／setup 錯誤不算紅燈證據。
