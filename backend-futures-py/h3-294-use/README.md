# H3 294 跟單

雙擊專案根目錄的 `run-windows-services.cmd` 會一併啟動 294。未設定或下單開關關閉時，服務會待命，不登入券商。

1. 在本目錄的 `.env` 填入 294 專用的 `API_KEY`、`SECRET_KEY`、`PERSON_ID` 和完整期貨帳號 `H3_294_ACCOUNT_ID`。若沒有 `.env`，先複製 `.env.example`。登入後的預設期貨帳號必須相符。
2. 把 294 的憑證放在本目錄，檔名須符合 `CA_PATH`，預設為 `Sinopac_294.pfx`。
3. 確認 `H3_294_UNIT`（預設 1 口）後，準備實盤下單時才把 `H3_294_ENABLE_ORDERS` 改成 `true`。
4. 設定只在啟動時讀取。若容器已在待命，在專案根目錄執行 `docker compose --profile h3-294 restart h3-294-use` 重新載入設定。只修改檔案不會停止已啟用的交易。

與 Shane 共用 H3 訊號檔，各自從啟動時的檔尾讀取新訊號。多空訊號會先依券商實際部位全平，確認空手後再進場，同方向也一樣。空手訊號只全平。帳本和紀錄分別存於本目錄的 `runtime` 和 `records`。
