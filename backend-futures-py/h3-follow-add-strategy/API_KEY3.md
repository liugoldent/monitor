# 永豐 API_KEY3 條件跟單

啟動時從 `backend-futures-py/.env` 讀取 `API_KEY3_H2_UNIT` 與 `API_KEY3_H3_UNIT`，各預設 1 口。單口歷史與觸發門檻維持原值，只有下單目標依各策略口數換算。變更前請確認對應策略帳本已歸零且無待核對委託。若非零帳本口數與新設定不符，服務會停止送單，須先恢復原設定並核對持倉。

| 策略腿 | 啟動條件 | 解除條件 |
|---|---|---|
| H3 | H3 單筆已平倉虧損至少 1,000 點，或 H3 連輸 2 筆 | H3 回到原始單口累計損益前高 |
| H2 | H2 連輸 4 筆 | H2 回到原始單口累計損益前高 |
| H2 | H3 原始單口回撤至少 750 點 | H3 回到原始單口累計損益前高 |

達標後，下一筆對應策略的進場訊號才跟單。H3 跨策略啟動時，H2 的進場時間戳須較晚。回撤歸零確認當下解除相應條件。H2 的兩條條件同時有效時只套用一次 H2 設定口數，兩條都解除才把目標歸零。H3 共用同一個解除條件，只套用一次 H3 設定口數。

收到有效新訊號後，依序回放單口交易歷史與兩路後續訊號，重算 H2、H3 的目標，再按「H2 目標＋H3 目標－券商同月實際淨部位」送單。手動成交會反映在券商庫存。差額為零時不送委託。歷史缺漏、行情缺漏或券商庫存無法核對時暫停送單。沿用永豐微台實際月份的 MKT／IOC／Auto、同月撤單、庫存核對、委託保護及結算日換月。未確認委託須核對原單與庫存後才能繼續。

## 歷史和啟動

- H2 從 TradingView 逐筆匯出回溯，讀取配對進出場及最後未平倉輪次。預設尋找 `runtime/api_key3/h2.csv`，其次使用者的 `Downloads/h2.csv`。可用 `--h2-history` 或 `API_KEY3_H2_HISTORY` 指定位置。
- H3 優先從 `runtime/api_key3/h3.csv` 的 TradingView 逐筆匯出回溯，可用 `--h3-history` 或 `API_KEY3_H3_HISTORY` 指定。未指定且無匯出時，讀取 `../tv_doc/h_trade.csv`。接續階段使用共用訊號服務的康和優先／Telegram 備援紀錄。
- H2 或 H3 的有效新訊號改變虛擬方向時，依序使用永豐同月微台快照、永豐同月即時成交、API_KEY／API_KEY2 已確認的同訊號成交、Yahoo 股市同月微台成交、TradingView `MXF1!` 最新已收盤的一分鐘 K 棒收盤價。永豐及 Yahoo 的成交必須在 10 秒內，永豐快照逾時為 2 秒。API_KEY3 唯讀查詢其他實盤帳本，優先用 API_KEY 的 H2／H3 確認價，其次用 API_KEY2 的 H3 確認價。此層最多等 1 秒，並核對訊號、合約、全數成交及訊號後 10 秒內的確認時間。Yahoo 使用指定月份的商品頁，例如 `TMFL6` 對應 `WTMZ6`。TradingView 備援以取價當下已收到的資料為準，按 K 棒收盤時間選最新一根。有效價位、合約、時間和來源會寫入帳本供重算。逾 30 秒的訊號只更新歷史。歷史重算優先使用已保存的價格，缺少價格的歷史訊號取上一根 `MXF1!` 一分鐘 K 棒收盤價。
- 程式啟動時先建立行情索引，再重算目標並記錄查倉差異。通過 30 秒時效的有效新訊號才會觸發差額單。啟動後只需讀取新增行情。SQLite 保留訊號處理、實盤委託及復原所需的資料，平常收到訊號時以歷史回放結果重算目標。停機期間的歷史也會參與計算。
- H2 匯出應涵蓋至即時訊號可接續的位置。若中間有交易缺漏，請用較新的 H2 匯出補齊歷史。
- 登入讀取 `../.env` 的 `API_KEY3`、`SECRET_KEY3`、`PERSON_ID3`。憑證依序使用 `CA_PATH3`、`CA_PATH` 或 `../Sinopac.pfx`。`API_KEY3_ACCOUNT_ID` 必須填第三帳號的永豐期貨帳號，以便核對券商回傳的帳戶。首次連線會把證券商及期貨帳號綁定專用帳本。通知使用同一份 `.env` 的 `DISCORD_INCREASE_INVESTMENT`。

## 本機檢查及執行

在具有專案依賴的 Python 環境中，從專案根目錄執行離線檢查，會印出歷史筆數、回撤、連輸和目前條件。

```powershell
python backend-futures-py/h3-follow-add-strategy/api_key3_monitor.py --check-config
```

Docker 可使用 `runtime/api_key3/h2.csv` 和 `runtime/api_key3/h3.csv` 作為回溯的起點。更新匯出後先在容器內離線檢查，再重啟 API_KEY3 讀取新版歷史。

```powershell
docker compose run --rm --no-deps api-key3-follow python /app/backend-futures-py/h3-follow-add-strategy/api_key3_monitor.py --check-config
```

`docker compose up` 與 Windows 一鍵啟動會啟動 `api-key3-follow`。它有獨立的容器、永豐連線、帳本及記錄。Windows 一鍵啟動會先啟動原有服務，再啟動 API_KEY3，API_KEY3 啟動失敗只在自己的日誌顯示。核對帳號、拒單或庫存錯誤也在 API_KEY3 容器內處理。

補上設定後，可用 `docker compose restart api-key3-follow` 只重啟 API_KEY3，或用 `docker compose logs -f api-key3-follow` 查看日誌。
