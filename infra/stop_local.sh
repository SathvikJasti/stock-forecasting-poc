#!/usr/bin/env bash
# Stop the locally served agents (8101-8104) and orchestrator (8100) by port. Windows Git Bash.
for port in 8100 8101 8102 8103 8104; do
  for pid in $(netstat -ano | grep ":$port " | grep LISTENING | awk '{print $5}' | sort -u); do taskkill //F //PID "$pid" >/dev/null 2>&1; done
done
echo stopped
