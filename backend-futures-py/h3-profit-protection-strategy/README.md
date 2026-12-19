# 永豐 2 H3／H2 固定口數跟單

使用 `API_KEY2`／`SECRET_KEY2`，與 API_KEY 共用訊號來源及淨部位下單流程。帳戶、委託、通知與交易紀錄分開。現行 `protection_account.BROKER_SIMULATION=False` 為實盤。

## 交易規則

- 啟動時從 `backend-futures-py/.env` 讀取 `API_KEY2_H3_UNIT`（預設 1）與 `API_KEY2_H2_UNIT`（預設 0）。程序環境變數優先。兩者皆須為非負整數，變更後需重啟。
- 設為 0 的策略不讀取訊號、不撤單、不下單。兩者皆為 0 時不登入券商。停用前已有的部位不在啟動時平倉，下一筆啟用策略的有效訊號會將停用策略的目標歸零。
- 監看啟用策略的 `h3_signal_events.jsonl` 與 `h2_signal_events.jsonl`，從檔尾開始，依抵達時間處理。沿用 API_KEY 的時效、去重和重連核對規則。
- 新有效訊號先撤銷當月微台掛單（含手動掛單），確認後查倉。委託差額為 H3 目標加 H2 目標減去券商實際庫存。差額為零不送單。反手可能超過單一策略設定口數。
- 首次切換時將舊帳本的已確認部位歸到 H3，H2 從 0 開始。保留舊損益紀錄，後續改記合併淨部位成交。未確認舊委託須先核對。結算日沿用 API_KEY 自動換月。
- 實盤使用 `runtime/live/api_key2.live.sqlite` 與 `records/live/`。模擬使用 `runtime/simulation/api_key2.simulation.sqlite` 與 `records/simulation/`。保留舊 EF 執行鎖與帳本檢查。

## 設定與啟動

沿用上層 `.env` 的 `API_KEY2`、`SECRET_KEY2`、`PERSON_ID2`、`CA_PATH2`、必填 `H3_PROTECTION_ACCOUNT_ID`，以及專用通知 `DISCORD_H3_TP_WEBHOOK_URL`。保留既有服務與設定名稱以免影響部署。

要啟用目前設定模式的跟單，先設定：

```dotenv
H3_PROTECTION_ENABLE_ORDERS=true
```

在專案根目錄檢查設定（不登入、不通知、不送單）：

```powershell
docker compose --profile h3-protection run --rm --no-deps --entrypoint python h3-profit-protection-strategy /app/backend-futures-py/h3-profit-protection-strategy/protection_monitor.py --check-config
```

啟動／套用程式更新：

```powershell
docker compose --profile h3-protection up -d --no-build --no-deps --force-recreate h3-profit-protection-strategy
docker compose logs --tail 50 -f h3-profit-protection-strategy
```

須有既存映像及運行中的 `h3-signal-router` 與 `h2-signal-router`；TG relay 保留為備援來源。一般 Compose 仍為選用 profile；Windows 一鍵啟動自 2026-10-29 起會自動選用此 profile，與 API_KEY 策略一起啟動。雙擊 `stop-windows-services.cmd` 可一併停止。啟動通知顯示「H3／H2 跟單啟動」及實際 `simulation` 模式；目前為 `simulation=False`（真實下單）。

## 離線驗證

```powershell
python -m unittest discover -s backend-futures-py/h3-follow-add-strategy/tests -p test_api_key_portfolio.py -v
```

測試使用替身券商，驗證舊帳本可接續，以及淨額下單、反手與零口停用。
