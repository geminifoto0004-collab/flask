# AGENTS.md — 修改前必讀：正式服務與分支隔離

**本分支 Render 帳號：0005；對應服務：xingwang-crawler。**


## 本分支部署識別（2026-11-28 已查 Render 設定）

- Repository: `geminifoto0004-collab/flask`
- 本分支：`isolation/crawler-service-20261029`
- 對應服務：`xingwang-crawler`
- 用途：ITI MONITOR、Aduana ETA、Telegram 報表、免箱期
- 正式或測試網址：https://xingwang-crawler.onrender.com
- 狀態：未停用；自動部署開啟
- Root directory：repository 根目錄

### 同 repository 的全部已核實 Render 服務

| 服務 | URL | 分支 | 啟動命令 | 狀態 / 用途 |
|---|---|---|---|---|
| flask | https://flask-393d.onrender.com | `main` | `gunicorn app:app` | 未停用；自動部署開啟；主站；具體功能路由須查原始碼 |
| xingwang-crawler | https://xingwang-crawler.onrender.com | `isolation/crawler-service-20261029` | `gunicorn crawler_app:app --workers 1 --threads 2 --timeout 120` | 未停用；自動部署開啟；ITI MONITOR、Aduana ETA、Telegram 報表、免箱期 |
| xingwang-stock | https://xingwang-stock.onrender.com | `xingwang-stock` | `uvicorn xingwang_miniapp.miniapp_server:app --host 0.0.0.0 --port $PORT --workers 1` | 未停用；自動部署開啟；STOCK |
| xingwang-stock-miniapp | https://xingwang-stock-miniapp.onrender.com | `xingwang-telegram-miniapp-v1` | `uvicorn xingwang_miniapp.miniapp_server:app --host 0.0.0.0 --port $PORT --workers 1` | 已停用；自動部署設定開啟；舊 MINIAPP；禁止擅自恢復 |


本文件是此 repository 的維護規則。任何 AI 或開發者開始診斷、修改、提交或部署前，必須先閱讀。最後核實：2026-11-28。

## 1. 已核實的正式服務對照

| 功能 / 服務 | 正式網址 | GitHub 分支 | 啟動入口 |
| --- | --- | --- | --- |
| XINGWANG ITI MONITOR / CRAWLER（含 Telegram 報表、Aduana ETA、航次、免箱期） | https://xingwang-crawler.onrender.com | `isolation/crawler-service-20261029` | `crawler_app:app` |
| main 分支的其他功能 | 必須另行核實 Render 實際服務設定 | `main`（不是 CRAWLER 的部署分支） | 依實際服務設定 |

GitHub repository: `geminifoto0004-collab/flask`。同一 repository 有多個獨立部署分支，絕不能因 repository 名稱相同就假設使用 main。CRAWLER 的 Render 自動部署已啟用（2026-11-28 核實）；文件提交亦可能觸發部署。

## 2. 每次修改前的強制檢查

1. 由使用者提供的 URL、截圖或明確功能辨識目標服務。
2. 讀取 Render 該服務的實際 repo、branch、start command、目前 live commit；此表是導航，不替代即時核對。若無法核實，不得宣稱已確認部署。
3. 從目標分支讀取原始碼、測試與維護文件，禁止預設讀取 main。
4. 修改、測試、提交均明確指定目標 branch；確認 diff 只涵蓋本次需求。
5. 禁止為了同步單一修正而合併整個 main、切換正式服務分支、覆蓋其他分支、回退歷史修改或改動無關功能。跨分支移植須比較各分支原始碼並逐項套用必要差異；涉及其他分支的修復須另取得明確授權。
6. 更新完成後核對 Render 最新部署 commit 與狀態（live / building / failed），再驗證目標網址的實際功能。GitHub 提交成功不等於部署成功，也不等於正式資料驗證通過。

## 3. ITI MONITOR / Aduana ETA 專項

- 一律先查 CRAWLER 分支 `isolation/crawler-service-20261029`。
- 主要檔案：`services/aduana_free_time_service.py`、`services/monitor_service.py`、`templates/reports/iti_telegram_report.html`、`crawler_app.py`。
- 2026-11-28，ETA 多航次與新貨櫃提前刷新修正已移植至 CRAWLER，commit `2171a6a57aa8ddba4fa9256eaaddf6ab57957d62`。此為歷史定位，不代表目前 live commit。
- 同船多航次應依航次與提櫃資料判斷，不能只按船名認定唯一航次；日期推斷不是確證，遇到衝突應保留不確定性。
- 報表優先讀 TiDB；背景刷新需節流及重試，避免每次瀏覽重新查海關。勿無故清空快取、刪除資料、變更 schema、修改原本 ITI/ZOFRI 或免箱期計算規則。
- ETA 缺失先查正式分支、部署、日誌與 TiDB 航次紀錄，區分來源缺失、連線錯誤、快取及匹配問題。沒有實測證據不得宣稱問題已解決。

## 4. 回報規則

只回報本次變更：改了什麼、修改檔案、測試通過/失敗/未測、更新與確認方法、風險。明確列出目標服務、分支、commit 和實際部署狀態。禁止把未執行的測試標為通過。

## 全部服務共用的維護要求

1. 修改前必須讀取目標分支根目錄 AGENTS.md，按使用者提供的網址、功能或截圖辨識服務；禁止因為 repo 名稱或 main 分支相同而假設目標一致。
2. 在 Render 即時核對 service name、repository、branch、root directory、start command、最新 live commit 與自動部署設定。下表為 2026-11-28 的設定快照，不是當前 live commit 或健康狀態；不能以文件代替即時核對。
3. 所有讀取、修改、測試與提交都明確指定 repository 與 branch；改前比較分支和最新 commit，改後核對 diff，保留前版其他功能及使用者設定。禁止任意整包覆蓋、合併其他分支、回退歷史修改、切換 Render 分支或更改啟動入口。
4. 正式、預覽、測試、停用服務嚴格隔離。禁止未經明確授權將測試內容推到正式站、啟用停用服務、修改其他服務、改動環境變數、刪除資料或跨用資料庫；需要 migration 時先檢查相容性及備份策略。任何密碼、API key、token 不可寫入此文件。
5. 只改文件時 commit 使用 [skip render] 避免無意義重新部署。功能修改後，若需部署，確認正確服務的實際 commit 及 live / building / failed，再測試正式網址。不可把 GitHub 提交當作部署成功。
6. 回報只涵蓋本次：變更、檔案、測試結果（通過/失敗/未測）、更新與驗收、風險。不能把未執行的測試標為通過；若缺資料，說明限制。

## 全部 Render 帳號及服務對照（2026-11-28）

帳號使用尾號識別（geminifoto 系列）；不記錄完整電子郵件、密碼或金鑰。修改前先選對 Render 帳號與 workspace，再核實服務實際 repo、branch 和 live commit。

| Render 帳號尾號 | 服務 | 網址 | GitHub 專案 | 分支 |
|---|---|---|---|---|
| 0004 | flask | https://flask-393d.onrender.com | geminifoto0004-collab/flask | `main` |
| 0005 | xingwang-crawler | https://xingwang-crawler.onrender.com | geminifoto0004-collab/flask | `isolation/crawler-service-20261029` |
| 0006 | xingwang-stock | https://xingwang-stock.onrender.com | geminifoto0004-collab/flask | `xingwang-stock` |
| 0004 | xingwang-stock-miniapp（已停用） | https://xingwang-stock-miniapp.onrender.com | geminifoto0004-collab/flask | `xingwang-telegram-miniapp-v1` |
| 0006 | flask-town | https://flask-town.onrender.com | geminifoto0004-collab/flask-town | `main` |
| 0007 | fotonote | https://fotonote.onrender.com | geminifoto0004-collab/fotonote | `main` |
| 0007 | fotonote-v97-auth-preview | https://fotonote-v97-auth-preview.onrender.com | geminifoto0004-collab/fotonote | `v97-auth-tidb-preview` |
| 0007 | fotonote-stage6-test | https://fotonote-stage6-test.onrender.com | geminifoto0004-collab/fotonote | `stage6-tidb-b2` |
| 0008 | xingwang-nota | https://xingwang-nota.onrender.com | geminifoto0004-collab/xingwang-nota | `main` |

預覽、測試及停用服務不是正式站；不得未經授權啟用或切換分支。
