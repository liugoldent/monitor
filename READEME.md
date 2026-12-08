# restart Telegram signal relay
cd "$HOME\OneDrive\桌面\monitor"
docker compose up -d --build telegram-signal-relay

# start(看logs)
docker compose logs -f --tail 0 telegram-signal-relay

# stop
docker compose stop telegram-signal-relay

# 自動排程restart
schtasks /create /tn "Monitor Restart 0831" /sc daily /st 08:31 /it /tr "docker.exe container restart monitor"
schtasks /create /tn "Monitor Restart 1446" /sc daily /st 14:46 /it /tr "docker.exe container restart monitor"

# 自動排程stop
schtasks /change /tn "Monitor Restart 0831" /disable
schtasks /change /tn "Monitor Restart 1446" /disable

# 查看排程
taskschd.msc