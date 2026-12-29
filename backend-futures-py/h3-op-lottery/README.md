# H3 OP-Lottery V2 選擇權模擬服務

這個 Docker Compose 專案只有 paper 一個服務，使用本機 monitor-app:local 映像。它唯讀掛載既有 H3 訊號目錄，程式及資料庫均與原有下單程式分開。訂閱使用正式行情，成交完全由本機計算，沒有憑證、券商委託或切換實單的功能。報價與模擬成交可能不同於實際成交。

## 管理

請在本目錄執行。不要刪除 h3-op-lottery_state 卷，否則會遺失每日登入保護及模擬紀錄。不要把展開的 Compose 設定或容器環境貼到紀錄中。

```powershell
docker compose -p h3-op-lottery --env-file ../.env -f compose.yaml up -d --no-deps --no-build --pull never paper
docker logs --tail 30 monitor-h3-op-lottery-paper
docker exec monitor-h3-op-lottery-paper cat /state/events.jsonl
docker compose -p h3-op-lottery --env-file ../.env -f compose.yaml stop paper
```

離線測試使用 `python -B -m unittest -v`，不需要永豐金鑰或網路。容器只接收 API_KEY3、SECRET_KEY3 及 DISCORD_OP_LOTTERY_WEBHOOK_URL 三個專案設定。Discord 訊息標示 V2 與純模擬。失敗的通知保存在獨立卷，背景每 5 秒重試，網路逾時可能重複送達。

## 判斷規則

選約時透過 Shioaji 的 `api.Contracts.Options.get(group)` 查詢各群組，微台報價使用 `api.Contracts.Futures.TMF.TMFR1`。未掛牌或空群組直接略過，查詢或讀取合約發生例外時停止當日模擬。容器日誌及持久卷的 `/state/errors.jsonl` 會保留時間、處理階段、例外類別和完整堆疊，並遮蔽設定中的 API 金鑰和 Discord webhook 網址。可用 `docker exec monitor-h3-op-lottery-paper tail -n 5 /state/errors.jsonl` 查看最近五筆。

- 臺北時間，讀取 h3_signal_health.json 及 h3_signal_events.jsonl。以 received_at 的 08:46、08:47 為訊號分鐘，僅接受前一筆方向相反且兩者皆非空手的訊號。與成交紀錄的分鐘戳可能有差異。08:48 起檢查。進場前反向或轉平則取消，當日不再進場。
- 依 txo_calendar.py 的 2026、2027 交易日表排除週末及休市日，其他年份暫停。遇臨時休市或新年度需更新後重啟。所有交易日皆可觸發，無 H2 條件。登入後從臺指選擇權週契約和月契約的 delivery_date 找出當天或之後最早到期日。只在該期選約，缺價不換遠期。
- 以微台近月為參考，H3 轉多只看 Call，轉空只看 Put。依訂閱時的微台價格，由近到遠訂閱最多 48 檔同向價外合約，08:59:48 再確認方向。
- 預設 09:00:00 在一秒內選約。要求微台成交不超過 5 秒、雙邊有效五檔不超過 3 秒，委賣有量。最佳委賣須不超過 20 點，且最佳委賣減最佳委買須不超過 2 點（含）。從已訂閱且符合條件的價外合約中，選履約價離選約時微台現價最近的一檔。以第一檔委賣模擬買進一口，沒有合適報價直接跳過。價差限制只適用於進場，不阻擋出場。單筆權利金上限 1,000 元，未扣費稅與滑價。
- 進場後只保留持有合約的行情訂閱，不再檢查 H3。12:00 固定觸發平倉，使用三秒內有效第一檔委買。缺價會等到第一筆有效委買，另記實際出場時間。13:30 仍缺價則記 unpriced，不推估損益。
- 若程序當天中斷，保留紀錄，不自動重新登入或重建當日部位。隔天獨立重新判斷。
- 平日 09:00 尚無紀錄時透過 Discord 說明未進場原因。09:05 前可補發，當日不重複。

## V2 績效

沿用原 paper 容器與 /state，每次啟動、進場與平倉時從每日帳本重算，舊版本交易不納入。以臺北進場日到合約到期日的日曆天數分 D0、D1、D2+。平倉通知附各組累計摘要，完整報表可執行下列指令。

```powershell
docker exec monitor-h3-op-lottery-paper cat /state/performance-v2.json
```

毛損益以新臺幣計，不扣手續費、稅或滑價。closed 含損益兩平，win_pct 為獲利筆數除以已平倉筆數。avg_loss 與 gross_loss 以正數表示，pf 為總獲利除以總虧損，expectancy 為平均每筆毛損益。無分母時為 null。unresolved 為已進場但尚無確定平倉結果的筆數，單列且不計入勝率及損益。

## 買方平倉保護

Call 和 Put 都只模擬買進一口。出場前會重新讀取當日模擬帳本，確認合約代碼、Call／Put、履約價及進場紀錄一致，且仍有一口買方持倉。平倉後 `long_qty` 歸零，`qty` 保留原成交口數。無倉、已平倉、數量異常或帳本無法核對時，停止當日模擬並通知，不補賣。此檢查只適用本機模擬部位，不查詢券商庫存，也不送出實單。

## 用量邊界

應用程式每日本身最多呼叫一次 login、一次 usage、一次微台訂閱及 48 次選擇權訂閱，總計最多 49 次訂閱嘗試，取消不回補額度。不輪詢行情、帳務、歷史或持倉。登入後若共用連線數已達 5 或無法確認則退出該次行情連線。登入本身佔一個共用名額，無法事前檢查其他服務的即時占用。SDK 內部重連、合約同步與其他服務的用量不在這個計數中。詳見[永豐使用限制](https://sinotrade.github.io/zh/tutor/limit/)。
