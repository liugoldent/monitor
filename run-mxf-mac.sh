#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/backend-futures-py"
export TZ=Asia/Taipei
py=.venv-mxf/bin/python
fail() { echo "$*" >&2; exit 1; }
command -v cloudflared >/dev/null || fail '請先執行 brew install cloudflared'
[[ -x "$py" ]] || fail '請先建立 backend-futures-py/.venv-mxf'
[[ -f .env ]] || fail '缺少 backend-futures-py/.env'
token=$("$py" -c 'import os, dotenv
print(os.getenv("CLOUDFLARED_TOKEN") or dotenv.dotenv_values("../.env").get("CLOUDFLARED_TOKEN") or "")')
[[ -n "$token" ]] || fail '根目錄 .env 缺少 CLOUDFLARED_TOKEN'
"$py" - <<'PY'
import socket
import monitor_mxf, webhook_server
if {v[4][0] for v in socket.getaddrinfo("webhook-server", 8080)} != {"127.0.0.1"}:
    raise SystemExit("請先確認 /etc/hosts 的 webhook-server 指向 127.0.0.1")
with socket.socket() as s:
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", 8080))
PY
mkdir -p tv_doc
if [[ "${1:-}" == --check ]]; then
  echo '本機設定檢查通過，尚未啟動服務。'
  exit 0
fi
pids=()
cleanup() {
  trap - EXIT INT TERM
  kill "${pids[@]}" 2>/dev/null || true
  wait || true
}
"$py" -u webhook_server.py &
web=$!
pids+=("$web")
trap cleanup EXIT
trap 'exit 130' INT TERM
health() {
  curl --noproxy '*' -fsS --max-time 2 http://webhook-server:8080/ | grep -qx 'Webhook Server Running'
}
for i in {1..20}; do
  health 2>/dev/null && break
  sleep 0.5
done
kill -0 "$web" && health || fail 'Webhook 啟動失敗'
"$py" -u monitor_mxf.py &
pids+=("$!")
"$py" -u market_archive.py &
pids+=("$!")
TUNNEL_TOKEN="$token" cloudflared tunnel run &
pids+=("$!")
echo '已啟動四個程序，請確認 Tunnel 連線紀錄。按 Ctrl+C 全部停止。'
while sleep 2; do
  for pid in "${pids[@]}"; do
    kill -0 "$pid" 2>/dev/null || fail "程序 $pid 已結束，一併停止其他服務。"
  done
done
