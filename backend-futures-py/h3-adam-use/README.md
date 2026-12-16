# Adam H3 跟單

讀取共用 `telegram-relay-records/h3_signal_events.jsonl`。每筆新的 H3 多單或空單訊號，不論目前方向，均先查詢券商實際庫存，全平並確認空手後，再依訊號方向進 `.env` 中的 `ADAM_UNIT` 口。明確空手訊號只平倉。同一訊號 ID 不重複下單；重啟從訊號檔尾開始，只查倉等待新訊號，不立即平倉、不補歷史訊號。手動部分停利、全平或增減倉造成口數不同時，下一筆新訊號會同步實際剩餘口數全平。未知、部分成交或未確認委託保留 guard，不自動重送；查倉失敗、其他月份或同時多空庫存仍等待核對。

目前 `adam_account.py` 設定為 `BROKER_SIMULATION = False`（永豐正式下單），修改模式後須重啟 Adam 服務。帳號金鑰、個人身分、憑證路徑、選填的預期期貨帳號與 `ADAM_UNIT` 全部從本目錄 `.env` 載入，不讀取上層 `.env`。`H3_ADAM_ACCOUNT_ID` 留空時使用登入後的預設期貨帳戶；有填才比對帳號，且登入後必須有可用的期貨帳戶。`ADAM_UNIT` 必須是正整數；修改後重啟服務才會套用，既有持倉仍按帳本實際口數全平，下次進場使用新 `ADAM_UNIT`。先複製 `.env.example` 為 `.env` 並填入資料；憑證可放本目錄或使用絕對路徑。`H3_ADAM_ENABLE_ORDERS=true` 才允許下單。

在本目錄執行 `python monitor_and_trade.py --check-config` 可檢查設定與檔案是否存在，不會登入或送單。此檢查無法確認登入後的實際帳號。建議填入 `H3_ADAM_ACCOUNT_ID` 以核對期貨帳號。

Adam 的帳本使用 `runtime/adam.sqlite`，交易紀錄及通知存於 `records/`。結算日沿用 H3 的 13:25 自動換月流程，若無法核對合約或委託即等待處理。
