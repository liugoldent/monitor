# 永豐策略清單

部署重啟後才會套用新設定，切換不會自動處理原有實盤持倉：

| 帳戶 | 策略 | 目錄 | 目前狀態 |
| --- | --- | --- | --- |
| 永豐 1（正式） | H2、H3 各固定 1 口，按帳戶淨部位送差額 | `h3-follow-add-strategy/` | API_KEY／SECRET_KEY，`simulation=False`；獨立帳本 `runtime/api_key.sqlite` |
| 永豐 2（Windows 一鍵啟動） | 依 H3 訊號固定進場 1 口 | `h3-profit-protection-strategy/` | API_KEY2，`BROKER_SIMULATION=False` 真實下單；獨立 `runtime/live/` 帳本；Windows 自動選用 `h3-protection` profile；通知 `DISCORD_H3_TP_WEBHOOK_URL` |

`telegram_signal_relay.py`、行情監控與 webhook 都是共用基礎設施。
永豐 2 的 H3 服務保留舊 EF 帳本核對及執行鎖。請保留 `ef-morning-weekend-hedge-strategy/runtime/` 掛載和共用的 `ef_trade_runtime.py`。
