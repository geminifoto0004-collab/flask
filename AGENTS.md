# AGENTS.md — 修改前必讀：服務與分支隔離

## 本分支部署識別（2026-11-28 已查 Render 設定）

- Repository: `geminifoto0004-collab/flask`
- 本分支：`xingwang-telegram-miniapp-v1`
- 對應服務：`xingwang-stock-miniapp`
- 用途：舊 MINIAPP；禁止擅自恢復
- 正式或測試網址：https://xingwang-stock-miniapp.onrender.com
- 狀態：已停用；自動部署設定開啟
- Root directory：repository 根目錄

### 同 repository 的全部已核實 Render 服務

| 服務 | URL | 分支 | 啟動命令 | 狀態 / 用途 |
|---|---|---|---|---|
| flask | https://flask-393d.onrender.com | `main` | `gunicorn app:app` | 未停用；自動部署開啟；主站；具體功能路由須查原始碼 |
| xingwang-crawler | https://xingwang-crawler.onrender.com | `isolation/crawler-service-20261029` | `gunicorn crawler_app:app --workers 1 --threads 2 --timeout 120` | 未停用；自動部署開啟；ITI MONITOR、Aduana ETA、Telegram 報表、免箱期 |
| xingwang-stock | https://xingwang-stock.onrender.com | `xingwang-stock` | `uvicorn xingwang_miniapp.miniapp_server:app --host 0.0.0.0 --port $PORT --workers 1` | 未停用；自動部署開啟；STOCK |
| xingwang-stock-miniapp | https://xingwang-stock-miniapp.onrender.com | `xingwang-telegram-miniapp-v1` | `uvicorn xingwang_miniapp.miniapp_server:app --host 0.0.0.0 --port $PORT --workers 1` | 已停用；自動部署設定開啟；舊 MINIAPP；禁止擅自恢復 |

## 全部服務共用的維護要求

1. 修改前必須讀取目標分支根目錄 AGENTS.md，按使用者提供的網址、功能或截圖辨識服務；禁止因為 repo 名稱或 main 分支相同而假設目標一致。
2. 在 Render 即時核對 service name、repository、branch、root directory、start command、最新 live commit 與自動部署設定。下表為 2026-11-28 的設定快照，不是當前 live commit 或健康狀態；不能以文件代替即時核對。
3. 所有讀取、修改、測試與提交都明確指定 repository 與 branch；改前比較分支和最新 commit，改後核對 diff，保留前版其他功能及使用者設定。禁止任意整包覆蓋、合併其他分支、回退歷史修改、切換 Render 分支或更改啟動入口。
4. 正式、預覽、測試、停用服務嚴格隔離。禁止未經明確授權將測試內容推到正式站、啟用停用服務、修改其他服務、改動環境變數、刪除資料或跨用資料庫；需要 migration 時先檢查相容性及備份策略。任何密碼、API key、token 不可寫入此文件。
5. 只改文件時 commit 使用 [skip render] 避免無意義重新部署。功能修改後，若需部署，確認正確服務的實際 commit 及 live / building / failed，再測試正式網址。不可把 GitHub 提交當作部署成功。
6. 回報只涵蓋本次：變更、檔案、測試結果（通過/失敗/未測）、更新與驗收、風險。不能把未執行的測試標為通過；若缺資料，說明限制。
