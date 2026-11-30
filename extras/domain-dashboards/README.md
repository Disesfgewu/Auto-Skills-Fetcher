# Domain Dashboards（選用擴充）

這個資料夾放的是舊版「領域儀表板」：專案管理（PM）看板、學術研究助理、秘書簡報助理，以及 GitHub 唯讀同步。
它們原本內建在主程式裡，現在已經移出 `auto_skills_fetcher` 主套件（見 Task P3-2），主程式不會再匯入這裡的任何模組。

原本的 `skillpack dashboard`、`skillpack launch`、`skillpack github-sync` 三個指令現在只會印出一行提示並以結束碼 2 離開。要用這些功能，請直接執行本資料夾裡的程式。

## 目錄結構

```
extras/domain-dashboards/
├── README.md
├── src/auto_skills_fetcher_extras/      # 原 src/auto_skills_fetcher/ 底下的三個模組
│   ├── assistant_hubs.py
│   ├── academic_ops.py
│   └── github_pm.py
├── skills/project-command-center/       # 原 skills/project-command-center/ 底下的儀表板檔案
│   ├── scripts/serve_dashboard.py
│   └── assets/dashboard.html
└── tests/test_domain_dashboards.py      # 從 tests/test_pipeline.py 移過來的測試
```

`project-command-center` skill 本身（`SKILL.md`、`scripts/audit_project_hub.py`、`references/`）仍然留在主程式的 `skills/project-command-center/`。`serve_dashboard.py` 會自動去那裡載入 `audit_project_hub.py`。

## 需求

- Python 3.10 以上
- `PyYAML`（主程式本來就需要）

## 啟動儀表板

以下指令都在 repo 根目錄執行。`serve_dashboard.py` 會自己把 `extras/domain-dashboards/src` 加進 `sys.path`，所以不用另外設定 `PYTHONPATH`。

```bash
# 專案管理看板（第一次執行時加 --init-sample，會建立範例 project-hub/）
python3 extras/domain-dashboards/skills/project-command-center/scripts/serve_dashboard.py \
  --hub ./project-hub --port 8765 --open --init-sample

# 學術研究助理
python3 extras/domain-dashboards/skills/project-command-center/scripts/serve_dashboard.py \
  --pack academic-research --hub ./research-hub --open --init-sample

# 秘書／簡報助理
python3 extras/domain-dashboards/skills/project-command-center/scripts/serve_dashboard.py \
  --pack exec-secretary-deck --hub ./secretary-hub --open --init-sample
```

其他參數（`--agent agy|claude|codex`、`--model`、`--effort`、`--codex-model`、`--host`、`--project-root`）請用 `--help` 查看。

## GitHub 唯讀同步（取代 `skillpack github-sync`）

```bash
PYTHONPATH=src:extras/domain-dashboards/src python3 -c "
from pathlib import Path
from auto_skills_fetcher_extras.github_pm import sync_github_readonly
snap = sync_github_readonly(Path('./project-hub'), repo=None, project_root=Path('.'))
print('synced', snap['repo'])
"
```

`repo=None` 時會從 git origin 自動判斷。這個同步只讀取資料，不會推送任何東西到遠端。

## 執行測試

這些測試不屬於主套件的測試，主程式的 CI 不會跑它們：

```bash
PYTHONPATH=src:extras/domain-dashboards/src \
  python3 -m unittest discover -s extras/domain-dashboards/tests -v
```

測試檔開頭也會自己設定 `sys.path`，所以不加 `PYTHONPATH` 也能執行。
