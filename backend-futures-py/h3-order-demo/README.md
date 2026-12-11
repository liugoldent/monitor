# H3 下單流程 Demo

這份範例用 Python 標準函式庫和記憶體內的假券商，示範收到方向訊號後如何決定買賣、口數與送單順序。整個流程可離線執行，範例中的訊號、持倉和委託都是假資料。

只要將本目錄交給對方，用 Python 3.10 或更新版本執行：

```bash
python monitor_and_trade.py
python shioaji_example.py
```

`monitor_and_trade.py` 示範訊號規則和異常情境。`shioaji_example.py` 示範永豐 Shioaji 的登入、期貨帳戶選擇、憑證啟用，以及撤單、組單、送單和成交核對。兩支程式都只使用本機假物件，無需安裝 Shioaji、連線或準備憑證檔。範例帳號、金鑰、身分證號和憑證密碼都是程式內的假值。

## 登入、選期貨帳戶與啟用憑證

1. `api = sj.Shioaji(simulation=True)` 建立 API 物件，再用 `api.login(api_key=..., secret_key=...)` 登入。Demo 裡的 `sj.Shioaji` 指向本機的 `FakeShioaji`，離線執行是由假物件提供。
2. 先讀 `api.futopt_account` 確認有預設期貨帳戶，再用 `api.list_accounts()` 篩出期貨帳戶，依 `broker_id` 和 `account_id` 找唯一符合的帳戶。Demo 用 `api.set_default_account(account)` 切到 `DEMO-ACCOUNT`，再重讀 `api.futopt_account` 核對。原 H3 程式使用登入後的預設期貨帳戶，有設定預期帳號時會比對並在不符時停止。Demo 額外示範如何指定另一個期貨帳戶。
3. `api.activate_ca(ca_path=..., ca_passwd=..., person_id=...)` 示範啟用憑證。Demo 用 `demo-certificate.pfx` 字串模擬成功，無須建立或開啟同名檔案。帳戶核對或憑證啟用失敗時，流程會在撤單及送單前停止。執行結束時呼叫 `api.logout()`。

API 呼叫參數可查閱官方文件。[Shioaji 登入與帳戶](https://sinotrade.github.io/tutor/login/)、[憑證啟用](https://sinotrade.github.io/tutor/prepare/token/)

## 永豐 API 串接順序

1. 刷新期貨帳戶狀態 `api.update_status(api.futopt_account)`，再用 `api.list_trades()` 找出同一帳戶、同一合約的掛單。把原本的 `Trade` 物件交給 `api.cancel_order(trade)`，刷新後按原委託 ID 核對狀態，確認結束才繼續。
2. 從 `api.Contracts.Futures.TMF` 取得月份合約，使用 `api.Order(...)` 組單。原程式一般 H3 訊號的平倉和開倉都用 `price=0`、`MKT`、`IOC`、`Auto`。`Cover` 是原程式走指定月份且只平倉的專用路徑，範例組單函式也保留了 `close_only` 欄位。
3. 呼叫 `api.place_order(contract, order)` 取得 `Trade`。回傳可能是 `PendingSubmit`。範例接著用原程式的 `api.update_status(trade=trade)` 寫法刷新，讀 `trade.status.status`、`trade.status.deal_quantity` 和 `trade.status.deals`。
4. 用 `api.list_positions(api.futopt_account)` 重查庫存。只有成交口數和目標庫存都吻合，才會從平倉進到下一筆開倉。

離線範例使用假月份合約和立即更新的回報，保留原程式的 API 參數和資料欄位。原程式另外會核對合約及交易時段、輪詢回報、保存委託狀態並處理重連。[Shioaji 期貨委託文件](https://sinotrade.github.io/tutor/order/FutureOption/)、[委託與成交狀態文件](https://sinotrade.github.io/tutor/order/UpdateStatus/)

## 三個操作在哪裡

| 操作 | 程式入口 | 怎麼處理 |
| --- | --- | --- |
| 送出前停止下單 | `OrderFlow.check_before_submit()` | 重查訊號是否過期、庫存是否變動。任一條件有問題就停止，券商不會收到這筆新單，所以也沒有委託編號。 |
| 送出新委託 | `OrderFlow.move_position()` → `FakeBroker.place_order()` | 以「目標庫存 − 目前庫存」決定方向與口數，送出市價 IOC，使用回傳的委託編號查成交並核對庫存。 |
| 撤銷已送出的掛單 | `OrderFlow.cancel_working_orders()` → `FakeBroker.cancel_order()` | 查出範例合約的未完成委託，逐筆以原委託編號撤單，再查委託狀態。若仍有掛單或撤單尚未確認，就暫停後續下單。 |

## 一筆訊號如何跑完

`OrderFlow.on_signal()` 先檢查訊號 ID、方向與到達時間。收到有效的新訊號後，先撤銷既有掛單，再查實際庫存。假設目前多單 3 口，收到固定開空 2 口的訊號，會先賣出 3 口平倉，確認庫存歸零後，再賣出 2 口開空。兩筆各有自己的委託編號和成交確認。

同方向但 ID 不同的訊號會重新走一遍。重複 ID 直接略過。空手訊號只做平倉。IOC 未成交的剩餘口數會結束，已成交的口數仍會反映在庫存。如果平倉只成交一部分，程式保留待確認狀態並停止開倉。

執行 `monitor_and_trade.py` 會依序看到正常撤單與反手、平倉部分成交、撤單尚未確認、送單前訊號過期。這支訊號範例用即時狀態模擬結果。登入和憑證的呼叫寫法集中在 `shioaji_example.py`。
