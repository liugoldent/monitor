# Docker 啟動說明

這份文件說明共用 Docker image 與 Compose 設定。平台入口另見：

- `docs/platform/macos.md`
- `docs/platform/windows.md`

原本的 `run-services.sh` 會用 macOS 的 `osascript` 開 iTerm 分頁；Docker 內不能跑 iTerm。
現在 `run-services.sh` 在容器內會自動改跑：

```text
scripts/run-services-docker.sh
```

## 啟動

### 數據記錄＋API_KEY H2／H3 固定口數策略（預設）

在 repo 根目錄執行：

```bash
docker compose up --build
```

背景執行：

```bash
docker compose up -d --build
```

Windows 也可直接執行：

```text
run-windows-services.cmd
```

Windows 一鍵啟動會開啟 11 個主服務與交易日誌頁籤，包含 API_KEY、API_KEY2、Shane、294、Adam 和 API_KEY3。API_KEY3 由獨立的 `api-key3-follow` 容器啟動，啟動或下單錯誤只在該服務處理。規則和設定見 [API_KEY3 條件跟單](backend-futures-py/h3-follow-add-strategy/API_KEY3.md)。
Windows 會啟用 `h3-protection`、`h3-shane`、`h3-294` 和 `h3-adam` profiles。Adam 使用獨立的正式帳戶，詳見 [Adam H3 跟單](backend-futures-py/h3-adam-use/README.md)。Shane 規則見 [Shane H3 跟單](backend-futures-py/h3-shane-use/README.md)。
[294 H3 跟單](backend-futures-py/h3-294-use/README.md) 使用獨立容器和設定。若未啟用 `H3_294_ENABLE_ORDERS`，容器會待命，不登入券商。模擬或正式模式由 `account294_account.py` 的 `BROKER_SIMULATION` 決定。
雙擊 `stop-windows-services.cmd` 會停止這些永豐策略及共用 Docker 服務，保留現有委託與部位。
群益、凱基原生 H3 不自動啟動。

看 log：

```bash
docker compose logs -f telegram-signal-relay
```

停止：

```bash
docker compose down
```

一般 Compose 預設啟動以下 7 個服務。康和本機優先與 TG 備援詳見 [雙來源說明](docs/h3-dual-source-signals.md)。

| 服務 | 用途 |
| --- | --- |
| `telegram-signal-relay` | H3／EF 訊號及原始事件記錄、Discord 轉發 |
| `h3-signal-router` | 唯讀查詢康和本機 H3，與 TG 備援去重後供兩策略讀取 |
| `monitor-mxf` | MXF 籌碼與股威游擊監控、資料記錄 |
| `webhook-server` | 接收並保存 TradingView K 棒 |
| `cloudflared` | 維持 TradingView webhook 對外連線 |
| `h3-flatten-reentry-strategy` | API_KEY／SECRET_KEY 正式帳戶，H2、H3 各固定 1 口，按淨部位下單 |
| `api-key3-follow` | API_KEY3 正式帳戶，H2／H3 條件跟單，Discord 通知使用 `DISCORD_INCREASE_INVESTMENT` |

停止策略程序不會自動平倉或撤單。

已移除四個 EF 交易服務。共用服務仍記錄 EF 原始訊號。

```text
Telethon H3、H2、EF 訊號 -> DISCORD_SIX_STRATEGY_WEBHOOK_URL
EF 訊號 -> backend-futures-py/tv_doc/six_strategy_signal_events.csv
H 進出場 -> backend-futures-py/tv_doc/h_trade.csv
H 原始部位事件 -> backend-futures-py/telegram-relay-records/h_position_events.csv
EF 原始部位事件 -> backend-futures-py/telegram-relay-records/ef_position_events.csv
TradingView 1 分 K -> backend-futures-py/tv_doc/webhook_data_1min.csv
MXF 籌碼 -> backend-futures-py/tv_doc/mxf_value.csv
Telegram 稽核紀錄 -> backend-futures-py/telegram-relay-records/telegram_signal_events.jsonl
```

每次服務程序啟動時，H relay、EF relay 與交易策略各自會向專用
Discord webhook 發送一次啟動通知；relay 的通知結果也會寫入稽核 JSONL。

`cloudflared` 現在隨預設清單啟動，使用專案根目錄 `.env` 的 `CLOUDFLARED_TOKEN`。
單獨套用既有 tunnel 時執行：

```powershell
docker compose up -d cloudflared
```

## 對外 port

```text
8080  webhook_server.py
5173  TX Trading（Windows 本機服務）
```

## Cloudflare tunnel

不要把 token 寫進 git。

如果要啟動 cloudflared，複製範本：

```bash
cp docker.env.example .env
```

然後把 `.env` 內的 `CLOUDFLARED_TOKEN=` 補上真實 token。
`docker compose` 會自動讀 repo 根目錄的 `.env`。

Cloudflare 需要有效 token 才能建立 tunnel；Windows 一鍵腳本會在缺少 token 時要求輸入。

## 重要掛載檔案

Docker image 不會打包 `.env` 和 `.pfx`，避免憑證被 bake 進 image。
`docker-compose.yml` 會從本機掛載這些檔案：

```text
backend-futures-py/.env
backend-futures-py/Sinopac.pfx
backend-heyu-node/.env
frontend-vue/.env
```

Windows 那台如果缺其中任何一個檔案，請先補齊。

Telegram relay 會使用下列本機 runtime 目錄；session 內容由根目錄
`.gitignore` 排除：

```text
backend-futures-py/telegram-relay-runtime/
```

需要重新授權 Telegram 時，在 Windows 執行：

```text
initialize-telegram-relay-session.cmd
```

## 只跑部分服務

直接指定 Compose 服務名稱。可先列出所有服務，再選擇要啟動的項目。

```bash
docker compose --profile '*' config --services
docker compose up -d webhook-server
```
