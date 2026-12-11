---
feature: verify-ruling
paths:
  - src/auto_skills_fetcher/verify/ruling.py
---
# verify-ruling — 使用者裁決：Codex 審查輪數用完後再給一輪（設計 §5.5）

【使用者】2026-12-01 變更：預設不限制 Codex 審查輪數，自動審查到通過為止，不需要人工裁決。
只有在 `.verify/config.yaml` 設定 `codex.max_rounds`（正整數）時才有上限；用完仍有 blocking 時才由使用者裁決。
審查輪數只由雜湊鏈收據推得（單一事實來源）：自該 feature 最近一次通過的審查（verdict pass 且沒有 blocking）之後，
已用輪數 = `review` 紀錄筆數，可用輪數 = 設定的上限 + `ruling`（action=grant-round）紀錄筆數（沒有上限時不限）。
`.verify/state.json` 不記錄審查輪數。
`skillpack verify grant-round <feature>` 是唯一的裁決入口，只給使用者在真正的終端機執行：
畫面顯示一次性確認碼，必須手動輸入才生效。agent 的 shell 沒有 TTY，因此無法代為執行。

裁決只「多給一輪 Codex 審查」，不會把 feature 標成通過；通過仍需要新的一輪 Codex
審查、綠燈、突變與自我檢查全部符合目前程式碼。信任根仍是重新執行，不是這筆裁決。

## 驗收條件

- [AC-verify-ruling-1] stdin 或 stdout 不是 TTY 時拒絕執行，結束碼 2，收據（因此審查輪數）不變，不寫 state.json
- [AC-verify-ruling-2] 顯示隨機確認碼，輸入不符（含空白輸入、EOF）時結束碼 1，收據（因此審查輪數）不變，不寫 state.json
- [AC-verify-ruling-3] 確認碼相符時，唯一的寫入是追加一筆 `ruling` 收據，使可用輪數加 1，剛好可以再跑一輪 Codex 審查；不寫 state.json（無法寫入也不影響）；收據寫入報錯但紀錄已完整落地時仍算核准
- [AC-verify-ruling-4] 確認碼相符時在收據追加 `ruling` 紀錄（action=grant-round、reason、rounds_before），雜湊鏈仍完整；收據寫入失敗且沒有落地時結束碼 1，什麼都沒核准
- [AC-verify-ruling-5] 依收據計算的已用輪數小於可用輪數時拒絕（沒有需要裁決的事，含已核准但還沒用掉的一輪），結束碼 1，不顯示確認碼
- [AC-verify-ruling-6] 找不到 feature 的規格時結束碼 2
- [AC-verify-ruling-7] `ruling` 紀錄不影響 AC 狀態與 feature 是否綠燈
- [AC-verify-ruling-8] 確認碼由 `secrets` 產生，至少 6 個字元，連續兩次執行不同
- [AC-verify-ruling-9] 輪數用完時 `verify review` 的錯誤訊息寫出 `skillpack verify grant-round <feature>`
- [AC-verify-ruling-10] `skillpack verify grant-round` 子指令已註冊，接受 feature 與 `--reason`
- [AC-verify-ruling-11] 裁決前先列出最近一輪 Codex 審查的 blocking 項目，讓使用者看過再決定
- [AC-verify-ruling-12] 審查輪數只由收據計算：最近一次通過的審查之後的 `review` 筆數為已用輪數，設定的上限（`codex.max_rounds`，測試中為 3）+ 同期間 grant-round 裁決筆數為可用輪數；通過的審查讓兩者重新起算；`verify review` 在已用 ≥ 可用時拒絕；舊 state.json 裡的 review_rounds 可讀入但不計
- [AC-verify-ruling-13] 收據無法讀取（損壞）時無法判斷輪數，`verify review` 與 `grant-round` 都拒絕（不當成 0 輪）
- [AC-verify-ruling-14] 未設定審查輪數上限時 grant-round 回報不需要裁決、結束碼 1、不顯示確認碼；收據不變，裁決紀錄也不會讓不限的可用輪數變成有限

## Codex 第 5 輪審查修正（先紅燈再實作）

- [AC-verify-ruling-15] 審查輪數只由雜湊鏈完整的收據計算：被改過但仍可解析的收據（改最後一筆的 hash、把 blocked 的審查改成 pass）讓 `review_rounds` 拋出錯誤，`grant-round` 與 `verify review` 都拒絕（不顯示確認碼、不呼叫 Codex、收據不變）
- [AC-verify-ruling-16] 輸入確認碼後，在該 feature 的檔案鎖內重新讀取並驗證收據、重新檢查已用 ≥ 可用，並在同一段鎖內追加 `ruling`；確認期間另一個終端機已核准、收據遭竄改、或鎖被審查／另一個裁決持有時都拒絕且不寫入，兩個終端機不會都核准；確認期間有審查跑過時以最新輪數記錄
- [AC-verify-ruling-17] 收據寫入報錯時，以寫入前的筆數之後的所有紀錄判斷我們的 `ruling` 是否已落地（之後有其他程序追加紀錄也不會誤判）；寫入前就存在的相同內容裁決、其他種類或內容不同的紀錄都不算

## Codex 第 6 輪審查修正（先紅燈再實作）

- [AC-verify-ruling-18] 收據檔或其目錄無法讀取（例如目錄沒有權限，`Path.exists()` 會回 False）時不當成沒有收據：`review_rounds` 拋出 OSError，`verify review` 拒絕且不呼叫 Codex，`grant-round` 拒絕、不顯示確認碼、不會顯示「0/3」，收據不變；確認後檔案鎖本身無法取得（建立或開啟失敗）時同樣拒絕、不寫入
